from __future__ import annotations

import contextlib
import csv
import functools
import hashlib
import html
import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Iterable, Iterator
from enum import IntEnum
from io import StringIO
from types import MappingProxyType
from typing import Any, NamedTuple

from .cellstyle import XStyle
from .dates import is_date_format, normalise_format
from .formula.deps import (
    DepKey,
    RangeIndex,
    RangeKey,
    extract_deps,
    has_dynamic_refs,
    reads_range_as_array,
)
from .formula.errors import ExcelError as ExcelErrorType
from .formula.errors import FormulaError, parse_error_literal
from .formula.evaluator import MAX_ARRAY_CELLS, _fill_info, _is_number, _untrim
from .formula.lexer import _BARE_COLUMN_RE as _BARE_NAME_RE
from .formula.lexer import (
    _ERROR_LIT_RE,
    COLRANGE,
    TRIM_SEPS,
    bare_span_ok,
    parse_number,
    trim_sep,
    whole_range,
)
from .formula.parser import TRIM_FUNCS, parse
from .sandbox import load_modules, validate_code, validate_formula


class Mode(IntEnum):
    EXCEL = 1
    HYBRID = 2
    PYTHON = 3

    @classmethod
    def parse(cls, value: object) -> Mode | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int) and value in (1, 2, 3):
            return cls(value)
        if isinstance(value, str):
            s = value.strip().lower()
            if s in ("1", "excel"):
                return cls.EXCEL
            if s in ("2", "hybrid"):
                return cls.HYBRID
            # Accept "legacy" as an alias for "python" so older JSON files
            # with `"mode": "LEGACY"` still load. The canonical name is
            # "python" -- jsonsave always writes `Mode.PYTHON.name`.
            if s in ("3", "python", "legacy"):
                return cls.PYTHON
        return None


MAXIN = 256
NCOL = 16384
NROW = 1048576

# Seconds one `recalc` may evaluate EXCEL- or HYBRID-mode formulas before the
# rest get #CALC!. It bounds a file built to hang the load; a million plain
# formulas take about 8 s.
RECALC_TIME_LIMIT = 30.0
MAXNAMES = 256
MAXCODE = 8192
CW_DEFAULT = 8
# Bounds for `Sheet.widths`, the per-column pixel widths a graphical frontend
# records. Wide enough to be usable, narrow enough that a corrupt or hostile
# file cannot lay out a sheet kilometres across.
COL_PX_MIN = 20
COL_PX_MAX = 2000
FILE_VERSION = 2

EMPTY = 0
NUM = 1
LABEL = 2
FORMULA = 3
# A cell painted by a neighbouring formula's spilled array. It holds the
# spilled value but no formula of its own; its anchor owns and recomputes
# it. Not persisted -- rebuilt on load by recomputing the anchor.
SPILL = 4

# Spill shapes are only known after a formula evaluates, so a spill can
# create/destroy cells whose consumers were not in the current topo pass.
# `recalc` re-runs the pass over the changed spill positions until the
# spill topology stabilises, bounded like the PYTHON fixpoint engine.
_MAX_SPILL_PASSES = 64


def _is_ndarray(obj: object) -> bool:
    """Check if obj is a numpy ndarray without importing numpy."""
    return type(obj).__module__ == "numpy" and type(obj).__name__ == "ndarray"


def _is_dataframe(obj: object) -> bool:
    """Check if obj is a pandas DataFrame without importing pandas."""
    mod = type(obj).__module__
    name = type(obj).__name__
    return mod.startswith("pandas") and name == "DataFrame"


def _is_series(obj: object) -> bool:
    """Check if obj is a pandas Series without importing pandas."""
    mod = type(obj).__module__
    name = type(obj).__name__
    return mod.startswith("pandas") and name == "Series"


_is_num = _is_number  # real numerics; bools excluded (Excel ranges don't auto-coerce)


def _as_double(v: Any) -> Any:
    """An int beyond double range becomes #NUM!, as Excel reports overflow."""
    if type(v) is int and not -sys.float_info.max <= v <= sys.float_info.max:
        from .formula.errors import ExcelError

        return ExcelError.NUM
    return v


def _unary_or_error(a: Any, op: Callable[[float], float]) -> Any:
    from .formula.errors import ExcelError

    if isinstance(a, ExcelError):
        return a
    if not _is_num(a):
        return ExcelError.VALUE
    return op(float(a))


def _vec_elem_op(a: Any, b: Any, op: Callable[[float, float], Any]) -> Any:
    """Per-element binary op with Excel-style type guard.

    ExcelError on either side propagates. Mixed numeric/non-numeric -> #VALUE!.
    """
    from .formula.errors import ExcelError

    if isinstance(a, ExcelError):
        return a
    if isinstance(b, ExcelError):
        return b
    if not (_is_num(a) and _is_num(b)):
        return ExcelError.VALUE
    try:
        r = op(float(a), float(b))
    except ZeroDivisionError:
        return ExcelError.DIV0
    except (ValueError, OverflowError, ArithmeticError):
        return ExcelError.NUM
    if isinstance(r, complex):
        return ExcelError.NUM
    return r


_UNSET: Any = object()


def _iter_state(cl: Any) -> tuple[Any, ...] | None:
    """What a cell's result is, for comparing one iteration with the next."""
    return None if cl is None else (cl.val, cl.err, cl.sval, cl.arr)


def _iter_change(a: tuple[Any, ...] | None, b: tuple[Any, ...] | None) -> float:
    """How far a cell moved in one iteration: the numeric change, else 0 or infinity."""
    if a == b:
        return 0.0
    if a is None or b is None:
        return math.inf
    x, y = a[0], b[0]
    if a[1:] == b[1:] and type(x) is float and type(y) is float:
        return 0.0 if x != x and y != y else abs(x - y)
    return math.inf


class Vec:
    # Memos for `numbers`, `first_error`, `rounded` and `exact_index`. A range
    # Vec is cached and shared by every formula reading that range in one
    # recalc, so each is computed once per range rather than once per consumer.
    # `data` is never mutated.
    _nums: list[float] | None = None
    _err: Any = _UNSET
    _r15: list[float | None] | None = None
    _index: dict[int, tuple[dict[str, int], dict[Any, int]] | None] | None = None
    # (rows, cols) of the range this Vec was cut from, when `_eval_range`
    # trimmed blank rows or columns past the used extent. None otherwise.
    full: tuple[int, int] | None = None
    # For an array computed elementwise from a trimmed range: that range's
    # (rows, cols) and the value each trimmed position would hold. `B:B<>""`
    # is FALSE there. Lets it broadcast against an untrimmed `ROW(B:B)`.
    fill_to: tuple[tuple[int, int], Any] | None = None
    # (sheet, col, row) of the range this Vec was read from, for implicit
    # intersection in a legacy formula. None for any computed array.
    origin: tuple[str | None, int, int] | None = None

    def __init__(self, data: Iterable[Any], cols: int | None = None) -> None:
        self.data: list[Any] = list(data)
        # Number of columns when this Vec materialises a 2D range (row-major).
        # None means shape is unknown / treat as 1D. Set by _eval_range when
        # building from a RangeRef so INDEX(rng, row, col) can re-index.
        self.cols: int | None = cols

    @property
    def tail(self) -> int:
        """Blank cells trimmed off the range this Vec was read from."""
        return self.full[0] * self.full[1] - len(self.data) if self.full else 0

    def numbers(self) -> list[float]:
        """The numeric elements as floats, per `_numeric_only`. Do not mutate."""
        if self._nums is None:
            self._nums = _numeric_only(self.data)
        return self._nums

    def first_error(self) -> Any:
        """The first ExcelError element, or None."""
        if self._err is _UNSET:
            from .formula.errors import first_error

            self._err = first_error(*self.data)
        return self._err

    def rounded(self) -> list[float | None]:
        """Each number at 15 significant digits, None for anything else. Do not mutate."""
        if self._r15 is None:
            from .formula.evaluator import sig15

            self._r15 = [sig15(float(v)) if _is_num(v) else None for v in self.data]
        return self._r15

    def exact_index(self, step: int = 1) -> tuple[dict[str, int], dict[Any, int]] | None:
        """First position of each value among every ``step``-th element.

        Text is keyed in lower case and everything else by ``(is_bool, value)``,
        as an exact lookup compares them: FALSE does not match 0. None means
        the caller scans: on the first call, because one lookup scans faster
        than it indexes, and when an element is unhashable.
        """
        if self._index is None:
            self._index = {}
            return None
        if step not in self._index:
            text: dict[str, int] = {}
            values: dict[Any, int] = {}
            try:
                for i, v in enumerate(self.data[::step]):
                    if isinstance(v, str):
                        text.setdefault(v.lower(), i)
                    elif not (isinstance(v, float) and v != v):  # NaN equals nothing
                        values.setdefault((isinstance(v, bool), v), i)
                self._index[step] = (text, values)
            except TypeError:
                self._index[step] = None
        return self._index[step]

    def __repr__(self) -> str:
        if self.is_2d:
            return f"Vec[{self.rows}x{self.cols}]({self.data!r})"
        return "Vec(" + repr(self.data) + ")"

    def __len__(self) -> int:
        return len(self.data)

    def __iter__(self) -> Iterator[Any]:
        return iter(self.data)

    def __getitem__(self, i: int) -> Any:
        return self.data[i]

    # -- Shape API (Phase 1: read-only views, no behaviour change) --

    @property
    def is_2d(self) -> bool:
        return self.cols is not None and self.cols > 0

    @property
    def rows(self) -> int:
        """Row count. For 1D Vecs this is the flat length."""
        if not self.is_2d:
            return len(self.data)
        assert self.cols is not None  # noqa: S101 -- type-narrowing after is_2d guard
        return len(self.data) // self.cols

    @property
    def shape(self) -> tuple[int, int]:
        """``(rows, cols)``. 1D Vecs report ``(len, 1)``."""
        if not self.is_2d:
            return (len(self.data), 1)
        assert self.cols is not None  # noqa: S101 -- type-narrowing after is_2d guard
        return (len(self.data) // self.cols, self.cols)

    def at(self, r: int, c: int) -> Any:
        """1-based 2D access. Treats a 1D Vec as a column vector (n×1)
        so ``at(i, 1)`` walks the flat data."""
        rows, cols = self.shape
        if not 1 <= r <= rows or not 1 <= c <= cols:
            raise IndexError(f"Vec.at({r},{c}) out of range for shape {self.shape}")
        if not self.is_2d:
            return self.data[r - 1]
        assert self.cols is not None  # noqa: S101 -- type-narrowing after is_2d guard
        return self.data[(r - 1) * self.cols + (c - 1)]

    def row(self, i: int) -> Vec:
        """1-based row extraction. Returns a 1D Vec.

        A 1D Vec is treated as a column vector (n×1), so ``row(i)``
        returns a 1-element Vec for valid ``i``.
        """
        rows, _ = self.shape
        if not 1 <= i <= rows:
            raise IndexError(f"Vec.row({i}) out of range for shape {self.shape}")
        if not self.is_2d:
            return Vec([self.data[i - 1]])
        assert self.cols is not None  # noqa: S101 -- type-narrowing after is_2d guard
        start = (i - 1) * self.cols
        return Vec(self.data[start : start + self.cols])

    def col(self, j: int) -> Vec:
        """1-based column extraction. Returns a 1D Vec.

        A 1D Vec is treated as a column vector (n×1), so ``col(1)``
        returns the whole vec; other indices raise.
        """
        _, cols = self.shape
        if not 1 <= j <= cols:
            raise IndexError(f"Vec.col({j}) out of range for shape {self.shape}")
        if not self.is_2d:
            return Vec(list(self.data))
        assert self.cols is not None  # noqa: S101 -- type-narrowing after is_2d guard
        return Vec([self.data[i * self.cols + (j - 1)] for i in range(self.rows)])

    def iter_rows(self) -> Iterator[list[Any]]:
        """Iterate rows as plain ``list``s. A 1D Vec is treated as
        column-shaped (n×1), so each element yields its own 1-element row."""
        if not self.is_2d:
            for v in self.data:
                yield [v]
            return
        assert self.cols is not None  # noqa: S101 -- type-narrowing after is_2d guard
        for i in range(self.rows):
            yield list(self.data[i * self.cols : (i + 1) * self.cols])

    def _binop(self, other: Vec | float, op: Callable[[float, float], Any]) -> Vec:
        if isinstance(other, Vec):
            # Two 2D Vecs: shapes must match exactly; mismatch -> #VALUE!
            # per element. Otherwise pair element-wise; the result inherits
            # whichever side carries shape (or self.cols if both do).
            if self.is_2d and other.is_2d and self.shape != other.shape:
                from .formula.errors import ExcelError

                n = max(len(self.data), len(other.data))
                return Vec([ExcelError.VALUE] * n)
            out_cols = self.cols if self.is_2d else other.cols
            return Vec(
                [_vec_elem_op(a, b, op) for a, b in zip(self.data, other.data, strict=False)],
                cols=out_cols,
            )
        return Vec([_vec_elem_op(a, other, op) for a in self.data], cols=self.cols)

    def _rbinop(self, other: float, op: Callable[[float, float], Any]) -> Vec:
        return Vec([_vec_elem_op(other, a, op) for a in self.data], cols=self.cols)

    def __add__(self, o: Vec | float) -> Vec:
        return self._binop(o, lambda a, b: a + b)

    def __radd__(self, o: float) -> Vec:
        return self._rbinop(o, lambda a, b: a + b)

    def __sub__(self, o: Vec | float) -> Vec:
        return self._binop(o, lambda a, b: a - b)

    def __rsub__(self, o: float) -> Vec:
        return self._rbinop(o, lambda a, b: a - b)

    def __mul__(self, o: Vec | float) -> Vec:
        return self._binop(o, lambda a, b: a * b)

    def __rmul__(self, o: float) -> Vec:
        return self._rbinop(o, lambda a, b: a * b)

    def __truediv__(self, o: Vec | float) -> Vec:
        return self._binop(o, lambda a, b: a / b)

    def __rtruediv__(self, o: float) -> Vec:
        return self._rbinop(o, lambda a, b: a / b)

    def __pow__(self, o: Vec | float) -> Vec:
        return self._binop(o, lambda a, b: a**b)

    def __rpow__(self, o: float) -> Vec:
        return self._rbinop(o, lambda a, b: a**b)

    def __neg__(self) -> Vec:
        return Vec([_unary_or_error(a, lambda v: -v) for a in self.data], cols=self.cols)

    def __abs__(self) -> Vec:
        return Vec([_unary_or_error(a, abs) for a in self.data], cols=self.cols)


# A trimmed whole-row result spills in full; a whole column (1048576 cells) does not.
_SPILL_PAD_CELLS = 1 << 16


def _spill_extent(v: Vec) -> tuple[Vec, tuple[int, int] | None]:
    """``v`` padded to its untrimmed shape when small enough, else that shape."""
    info = _fill_info(v)
    if info is None or info[0] == v.shape:
        return v, None
    rows, cols = info[0]
    if rows * cols <= _SPILL_PAD_CELLS:
        return _untrim(v, info), None
    return v, info[0]


def _numeric_only(data: Iterable[Any]) -> list[float]:
    """Excel rule: SUM/AVG/MIN/MAX/COUNT skip text and bools-from-ranges."""
    return [float(v) for v in data if _is_num(v)]


def _agg_operands(args: tuple[Any, ...]) -> list[float]:
    """Flatten several aggregate arguments into one numeric list. Only the
    multi-argument path uses this; one argument keeps its own fast paths,
    which read an ndarray whole rather than element by element."""
    out: list[float] = []
    for a in args:
        if isinstance(a, Vec):
            out.extend(a.numbers())
        elif _is_ndarray(a):
            out.extend(_numeric_only(a.flat))
        elif _is_num(a):
            out.append(float(a))
    return out


def SUM(x: Any, *rest: Any) -> float:
    if rest:
        return sum(_agg_operands((x, *rest)))
    if isinstance(x, Vec):
        return sum(x.numbers())
    if _is_ndarray(x):
        return float(x.sum())
    if not _is_num(x):
        return 0.0
    return float(x)


def AVG(x: Any, *rest: Any) -> float:
    if rest:
        nums = _agg_operands((x, *rest))
        return sum(nums) / len(nums) if nums else 0.0
    if isinstance(x, Vec):
        nums = x.numbers()
        return sum(nums) / len(nums) if nums else 0.0
    if _is_ndarray(x):
        return float(x.mean()) if x.size > 0 else 0.0
    if not _is_num(x):
        return 0.0
    return float(x)


def MIN(x: Any, *rest: Any) -> float:
    if rest:
        nums = _agg_operands((x, *rest))
        return min(nums) if nums else 0.0
    if isinstance(x, Vec):
        nums = x.numbers()
        return min(nums) if nums else 0.0
    if _is_ndarray(x):
        return float(x.min())
    if not _is_num(x):
        return 0.0
    return float(x)


def MAX(x: Any, *rest: Any) -> float:
    if rest:
        nums = _agg_operands((x, *rest))
        return max(nums) if nums else 0.0
    if isinstance(x, Vec):
        nums = x.numbers()
        return max(nums) if nums else 0.0
    if _is_ndarray(x):
        return float(x.max())
    if not _is_num(x):
        return 0.0
    return float(x)


def COUNT(x: Any, *rest: Any) -> int | float:
    if rest:
        return len(_agg_operands((x, *rest)))
    if isinstance(x, Vec):
        return len(x.numbers())
    if _is_ndarray(x):
        return int(x.size)
    return 1 if _is_num(x) else 0


def _scalar_or_error(x: Any, op: Callable[[float], float]) -> Any:
    from .formula.errors import ExcelError

    if isinstance(x, ExcelError):
        return x
    if x is None:  # a blank cell in a range reads as 0
        x = 0.0
    elif isinstance(x, (bool, str)):  # `ABS(TRUE)` is 1, `SQRT("25")` 5
        from .formula.evaluator import _to_number

        x = _to_number(x)
        if isinstance(x, ExcelError):
            return x
    if not _is_num(x):
        return ExcelError.VALUE
    try:
        return op(float(x))
    except (ValueError, OverflowError, ArithmeticError):
        return ExcelError.NUM


def _vec_per_elem(x: Vec, op: Callable[[float], float]) -> Vec:
    return Vec([_scalar_or_error(v, op) for v in x.data])


def ABS(x: Any) -> Any:
    if isinstance(x, Vec):
        return _vec_per_elem(x, abs)
    if _is_ndarray(x):
        return abs(x)
    return _scalar_or_error(x, abs)


def SQRT(x: Any) -> Any:
    if isinstance(x, Vec):
        return _vec_per_elem(x, math.sqrt)
    if _is_ndarray(x):
        import numpy as _np  # noqa: I001

        return _np.sqrt(x)
    return _scalar_or_error(x, math.sqrt)


def INT(x: Any) -> Any:
    if isinstance(x, Vec):
        return _vec_per_elem(x, lambda v: float(int(v)))
    if _is_ndarray(x):
        return x.astype(int)
    return _scalar_or_error(x, lambda v: float(int(v)))


UNTRUSTED_MSG = "not run: workbook Python not approved; reopen the file to approve"


def _make_eval_globals() -> dict[str, Any]:
    builtins = {
        "abs": abs,
        "min": min,
        "max": max,
        "sum": sum,
        "len": len,
        "int": int,
        "float": float,
        "round": round,
        "range": range,
        "enumerate": enumerate,
        "zip": zip,
        "map": map,
        "filter": filter,
        "list": list,
        "tuple": tuple,
        "True": True,
        "False": False,
        "None": None,
        "isinstance": isinstance,
    }
    g: dict[str, Any] = {
        # Frozen so a sandbox escape that obtains a reference to
        # `__builtins__` cannot inject new names that would persist
        # across formulas in the same recalc.
        "__builtins__": MappingProxyType(builtins),
        "math": math,
        "Vec": Vec,
        "SUM": SUM,
        "AVG": AVG,
        "MIN": MIN,
        "MAX": MAX,
        "COUNT": COUNT,
        "ABS": ABS,
        "SQRT": SQRT,
        "INT": INT,
        "pi": math.pi,
        "e": math.e,
        "inf": math.inf,
        "nan": math.nan,
        "sin": math.sin,
        "cos": math.cos,
        "tan": math.tan,
        "asin": math.asin,
        "acos": math.acos,
        "atan": math.atan,
        "atan2": math.atan2,
        "exp": math.exp,
        "log": math.log,
        "log2": math.log2,
        "log10": math.log10,
        "floor": math.floor,
        "ceil": math.ceil,
        "fabs": math.fabs,
        "fsum": math.fsum,
        "isnan": math.isnan,
        "isinf": math.isinf,
        "degrees": math.degrees,
        "radians": math.radians,
    }
    return g


class Cell:
    __slots__ = (
        "type",
        "val",
        "sval",
        "arr",
        "arr_cols",
        "matrix",
        "text",
        "fmt",
        "bold",
        "underline",
        "italic",
        "fmtstr",
        "ast",
        "ast_text",
        "err",
        "err_msg",
        "spill_parent",
        "spill_shape",
        "spill_full",
        "xstyle",
        "legacy",
        "cse",
        "cached",
    )

    def __init__(self) -> None:
        self.type: int = EMPTY
        # A bool for a boolean formula result (with `sval` "TRUE"/"FALSE"), so
        # a reader can tell it from the text "TRUE"; numerically still 1/0.
        self.val: float = 0.0
        self.sval: str | None = None
        self.arr: list[float] | None = None
        # When arr holds a 2D Vec result, arr_cols is the column count.
        # None means 1D (or no array).
        self.arr_cols: int | None = None
        self.matrix: Any = None
        # Spill bookkeeping. `spill_parent` is the (col, row) anchor of a
        # SPILL cell; None for every other cell. `spill_shape` is the
        # (rows, cols) rectangle a spilling anchor currently occupies;
        # None when the cell is not an anchor or is not spilling.
        self.spill_parent: tuple[int, int] | None = None
        self.spill_shape: tuple[int, int] | None = None
        # (rows, cols) of a whole-column result whose `arr` holds the used
        # rows only; the spill must fit and be unblocked at this size.
        self.spill_full: tuple[int, int] | None = None
        self.text: str = ""
        self.fmt: str = ""
        self.bold: int = 0
        self.underline: int = 0
        self.italic: int = 0
        self.fmtstr: str = ""
        self.ast: Any = None
        self.ast_text: str = ""
        self.err: Any = None
        self.err_msg: str | None = None
        # Font, fill, border and alignment beyond the fields above (see
        # `cellstyle`). Survives blanking the cell, as Excel's formatting does.
        self.xstyle: XStyle | None = None
        # A formula an xlsx stored without the dynamic-array flag: it reads a
        # range in a one-value position by implicit intersection, as Excel's
        # `@`. Cleared when the formula is edited.
        self.legacy: bool = False
        # A legacy (Ctrl+Shift+Enter) array formula's fixed range, ``(rows,
        # cols)``: its result is fitted to that range and never spills past it.
        self.cse: tuple[int, int] | None = None
        # The value Excel saved for a formula reading another workbook
        # (`[1]Data!A1`) beyond what `Grid.links` cached; None otherwise.
        self.cached: Any = None

    def clear(self) -> None:
        self.type = EMPTY
        self.val = 0.0
        self.sval = None
        self.arr = None
        self.arr_cols = None
        self.matrix = None
        self.text = ""
        self.fmt = ""
        self.bold = 0
        self.underline = 0
        self.italic = 0
        self.fmtstr = ""
        self.ast = None
        self.ast_text = ""
        self.err = None
        self.err_msg = None
        self.spill_parent = None
        self.spill_shape = None
        self.spill_full = None
        self.xstyle = None
        self.legacy = False
        self.cse = None
        self.cached = None

    def copy_from(self, src: Cell) -> None:
        self.type = src.type
        self.val = src.val
        self.sval = src.sval
        self.arr = list(src.arr) if src.arr is not None else None
        self.arr_cols = src.arr_cols
        self.matrix = src.matrix.copy() if src.matrix is not None else None
        self.text = src.text
        self.fmt = src.fmt
        self.bold = src.bold
        self.underline = src.underline
        self.italic = src.italic
        self.fmtstr = src.fmtstr
        self.ast = None
        self.ast_text = ""
        self.err = src.err
        self.err_msg = src.err_msg
        self.spill_parent = src.spill_parent
        self.spill_shape = src.spill_shape
        self.spill_full = src.spill_full
        self.xstyle = src.xstyle
        self.legacy = src.legacy
        self.cse = src.cse
        self.cached = src.cached

    def snapshot(self) -> Cell:
        c = Cell()
        c.copy_from(self)
        return c


class NamedRange:
    __slots__ = ("name", "c1", "r1", "c2", "r2", "sheet", "formula", "scope")

    def __init__(
        self,
        name: str = "",
        c1: int = 0,
        r1: int = 0,
        c2: int = 0,
        r2: int = 0,
        sheet: str | None = None,
        formula: str | None = None,
        scope: str | None = None,
    ) -> None:
        self.name = name
        self.c1 = c1
        self.r1 = r1
        self.c2 = c2
        self.r2 = r2
        # Sheet the range lives on, or None for a sheet-agnostic name that
        # resolves against whichever sheet the referencing formula is on
        # (the historical gridcalc behaviour; xlsx imports set it explicitly).
        self.sheet = sheet
        # `=0.2`, `=Data!$A$1*2` or `=LAMBDA(...)`: a name that is not a
        # rectangle, as Excel's Name Manager allows. The rectangle is unused.
        # EXCEL and HYBRID mode only.
        self.formula = formula
        # The sheet a sheet-scoped name belongs to, or None for the workbook.
        # A formula on that sheet sees it in place of a workbook name.
        self.scope = scope

    @property
    def key(self) -> str:
        """The name as `_build_named_ranges` keys it: `Data!Total` when scoped."""
        return f"{self.scope}!{self.name}" if self.scope else self.name


class Table:
    """An Excel table: a rectangle on ``sheet`` that structured references
    (`Table1[Amount]`) read by column name. ``header`` and ``totals`` are 1
    when the first or last row holds the column names or the totals.
    ``xml`` is the table part as read, written back on xlsx save; ``style``
    is its table style, such as `TableStyleMedium2`."""

    __slots__ = (
        "name",
        "sheet",
        "c1",
        "r1",
        "c2",
        "r2",
        "columns",
        "header",
        "totals",
        "xml",
        "style",
    )

    def __init__(
        self,
        name: str,
        sheet: str,
        c1: int,
        r1: int,
        c2: int,
        r2: int,
        columns: list[str],
        header: int = 1,
        totals: int = 0,
        xml: str | None = None,
        style: str | None = None,
    ) -> None:
        self.name = name
        self.sheet = sheet
        self.c1, self.r1, self.c2, self.r2 = c1, r1, c2, r2
        self.columns = columns
        self.header = header
        self.totals = totals
        self.xml = xml
        self.style = style

    def data_rows(self) -> tuple[int, int]:
        return self.r1 + self.header, self.r2 - self.totals


def _unique_columns(names: list[str]) -> list[str]:
    """Table column names as Excel makes them unique: a blank is the first
    free `ColumnN`, and a repeat (in any case) takes the first free suffix
    from 2. Earlier columns keep their names."""
    taken = {n.casefold() for n in names if n}
    seen: set[str] = set()
    out = []
    for name in names:
        if not name:
            k = 1
            while f"column{k}" in taken:
                k += 1
            name = f"Column{k}"
        elif name.casefold() in seen:
            k = 2
            while f"{name}{k}".casefold() in taken:
                k += 1
            name = f"{name}{k}"
        taken.add(name.casefold())
        seen.add(name.casefold())
        out.append(name)
    return out


def _resolve_struct_refs(node: Any, resolve: Callable[[Any], Any]) -> Any:
    """``node`` with each structured reference replaced by the range ``resolve``
    gives it, so dependencies are exact: a calculated column reading
    `[#This Row]` depends on its own row, not on the whole table."""
    import dataclasses

    from .formula.ast_nodes import CellRef as F_CellRef
    from .formula.ast_nodes import RangeRef as F_RangeRef
    from .formula.ast_nodes import StructRef as F_StructRef
    from .formula.evaluator import Reference

    def walk(n: Any) -> Any:
        if type(n) is F_StructRef:
            ref = resolve(n)
            if not isinstance(ref, Reference):
                return n
            start = F_CellRef(ref.c1, ref.r1, False, False, sheet=ref.sheet)
            if (ref.c1, ref.r1) == (ref.c2, ref.r2):
                return start
            return F_RangeRef(start, F_CellRef(ref.c2, ref.r2, False, False, sheet=ref.sheet))
        if isinstance(n, tuple):
            return tuple(walk(x) for x in n)
        if dataclasses.is_dataclass(n) and not isinstance(n, type):
            changes = {f.name: walk(getattr(n, f.name)) for f in dataclasses.fields(n)}
            if any(changes[k] is not getattr(n, k) for k in changes):
                return dataclasses.replace(n, **changes)
        return n

    return walk(node)


def _table_reference(t: Table, node: Any, row: int | None) -> Any:
    """The rectangle a structured reference ``node`` names in ``t``, for a
    formula on ``row``. Excel's errors: an unknown column or a missing header
    or totals row is #REF!; `#This Row` off the table's data rows is #VALUE!."""
    from .formula.errors import ExcelError
    from .formula.evaluator import Reference

    c1, c2 = t.c1, t.c2
    if node.col1 is not None:
        folded = [c.casefold() for c in t.columns]
        try:
            i, j = folded.index(node.col1.casefold()), folded.index(node.col2.casefold())
        except ValueError:
            return ExcelError.REF
        c1, c2 = t.c1 + min(i, j), t.c1 + max(i, j)
    d1, d2 = t.data_rows()
    areas = set(node.areas) or {"#data"}
    if "#all" in areas:
        r1, r2 = t.r1, t.r2
    elif "#this row" in areas:
        if row is None or not d1 <= row <= d2:
            return ExcelError.VALUE
        r1 = r2 = row
    else:
        spans = []
        for area, ok, lo, hi in (
            ("#headers", t.header, t.r1, t.r1),
            ("#data", True, d1, d2),
            ("#totals", t.totals, t.r2, t.r2),
        ):
            if area in areas:
                if not ok:
                    return ExcelError.REF
                spans.append((lo, hi))
        if areas == {"#headers", "#totals"} and t.r2 - t.r1 > 1:
            return ExcelError.REF  # not one rectangle
        r1, r2 = spans[0][0], spans[-1][1]
    return Reference(c1, r1, c2, r2, t.sheet)


_REF_RE = re.compile(r"(\$?)([A-Za-z]{1,3})(\$?)(\d+)")


class RefMatch(NamedTuple):
    chars_consumed: int
    col: int
    row: int
    abs_col: int
    abs_row: int


def refabs(s: str) -> RefMatch | None:
    """Parse a cell reference at the start of `s`.

    Returns a `RefMatch` (still tuple-unpackable as
    `n, col, row, abs_col, abs_row`), or None if no ref matches.
    """
    m = _REF_RE.match(s)
    if not m:
        return None
    absc = 1 if m.group(1) == "$" else 0
    letters = m.group(2).upper()
    absr = 1 if m.group(3) == "$" else 0
    rownum = int(m.group(4))
    if rownum <= 0:
        return None
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - ord("A") + 1)
    col -= 1
    if col >= NCOL:
        return None  # `XFE1` is a name, as in Excel
    row = rownum - 1
    return RefMatch(m.end(), col, row, absc, absr)


def ref(s: str) -> tuple[int, int, int] | None:
    """Parse a cell reference. Returns (chars_consumed, col, row) or None."""
    result = refabs(s)
    if result is None:
        return None
    n, col, row, _, _ = result
    return (n, col, row)


def _ref_at(text: str, i: int) -> RefMatch | None:
    """``refabs`` at ``text[i]``, or None when the match is part of a name.

    A reference cannot continue an identifier or number (`LOG10`, `Sheet1`,
    `1E5`) or be followed by a letter or `(` (`A1B`, `X1(`).
    """
    if i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_."):
        return None
    m = refabs(text[i:])
    if m is None:
        return None
    j = i + m.chars_consumed
    if j < len(text) and (text[j].isalnum() or text[j] in "_("):
        return None
    return m


def _range_end(text: str, at: int) -> tuple[str, RefMatch] | None:
    """The separator and second cell of a range whose first cell ends at ``at``:
    `:B2`, or a trim form such as `:.B2`."""
    sep = ":" if text.startswith(":", at) and not text.startswith(":.", at) else trim_sep(text, at)
    if sep is None:
        return None
    j = at + len(sep)
    m = refabs(text[j:]) if j < len(text) and (text[j] in "$" or text[j].isalpha()) else None
    if m is None or j + m.chars_consumed > len(text):
        return None
    k = j + m.chars_consumed
    if k < len(text) and (text[k].isalnum() or text[k] in "_("):
        return None
    return sep, m


def col_name(c: int) -> str:
    s = ""
    c += 1
    while c:
        c, rem = divmod(c - 1, 26)
        s = chr(ord("A") + rem) + s
    return s


def cellname(c: int, r: int) -> str:
    return f"{col_name(c)}{r + 1}"


def _emitref(rc: int, rr: int, ac: int, ar: int) -> str:
    s = ""
    if ac:
        s += "$"
    s += col_name(rc)
    if ar:
        s += "$"
    s += str(rr + 1)
    return s


def _skip_quoted(text: str, i: int) -> int | None:
    """Index just past the string literal starting at ``i``, or None if it is
    not a quote.

    Both formula transformers below walk raw text looking for things shaped like
    cell references, and a reference is shaped exactly like ordinary prose: the
    ``A1`` in ``="col A1 total"`` is indistinguishable from the ``A1`` in
    ``=A1+1`` without tracking quoting. Skipping literals wholesale is what
    keeps a copy/paste from silently editing the user's text.

    Handles both dialects, since formulas may be Excel or Python: a backslash
    escapes the next character (Python), and a doubled quote is a literal quote
    (Excel style). Single quotes count too -- they delimit strings in
    PYTHON mode and sheet names in Excel (``'My Sheet'!A1``), and in neither case
    should the contents be rewritten. An unterminated literal swallows the rest
    of the text, which is the conservative choice: better to adjust nothing than
    to corrupt something.
    """
    if i >= len(text) or text[i] not in ('"', "'"):
        return None
    q = text[i]
    j = i + 1
    while j < len(text):
        if text[j] == "\\" and j + 1 < len(text):
            j += 2
        elif text[j] == q:
            if j + 1 < len(text) and text[j + 1] == q:
                j += 2  # doubled quote: an escaped quote, not the end
            else:
                return j + 1
        else:
            j += 1
    return len(text)


def _strip_literals(text: str) -> str:
    """``text`` with every string literal emptied, e.g. ``len("A1")`` to
    ``len("")``, so a scan for references ignores prose."""
    out: list[str] = []
    i = 0
    while i < len(text):
        end = _skip_quoted(text, i)
        if end is None:
            out.append(text[i])
            i += 1
        else:
            out.append(text[i] * 2)
            i = end
    return "".join(out)


# `Sheet1!`, `'My Sheet'!` -- the sheet qualifier ahead of a reference.
_SHEET_QUAL_RE = re.compile(r"(?:'((?:[^']|'')*)'|([A-Za-z_][A-Za-z0-9_.]*))!")
# A 3D reference's qualifier: `Jan:Mar!` or `'Jan a:Mar b'!`.
_SPAN_QUAL_RE = re.compile(
    r"(?:'((?:[^':]|'')*):((?:[^':]|'')*)'|([A-Za-z_][A-Za-z0-9_.]*):([A-Za-z_][A-Za-z0-9_.]*))!"
)
# Stands for the sheet of a 3D reference, which no single-sheet edit matches.
_SPAN_SHEET = "\0span"


def _span_at(text: str, i: int) -> re.Match[str] | None:
    """The 3D qualifier at ``text[i]``, or None (`A1:Sheet2!` is a range)."""
    m = _SPAN_QUAL_RE.match(text, i)
    if m and m.group(3) is not None and not bare_span_ok(m.group(3), m.group(4)):
        return None
    return m


def _span_names(m: re.Match[str]) -> tuple[str, str]:
    if m.group(1) is not None:
        return m.group(1).replace("''", "'"), m.group(2).replace("''", "'")
    return m.group(3), m.group(4)


def _span_qual(first: str, last: str) -> str:
    """The qualifier for sheets ``first`` to ``last``, quoted as a whole if either needs it."""
    if _quote_sheet(first) == first and _quote_sheet(last) == last:
        return f"{first}:{last}!"
    return "'" + first.replace("'", "''") + ":" + last.replace("'", "''") + "'!"


def _rewrite_span_quals(text: str, fn: Callable[[str, str], tuple[str, str] | str | None]) -> str:
    """Rewrite each 3D qualifier in ``text`` by ``fn(first, last)``.

    ``fn`` returns new ends, None to keep the qualifier, or "#REF!" to replace
    the qualifier and its reference. String literals are skipped.
    """
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_."):
            out.append(text[i])
            i += 1
            continue
        m = _span_at(text, i)
        if m:
            new = fn(*_span_names(m))
            if new is None:
                out.append(m.group(0))
                i = m.end()
            elif isinstance(new, str):
                out.append(new)
                i = m.end()
                w = whole_range(text, i)
                if w is not None:
                    i = w[2]
                elif (r1 := _ref_at(text, i)) is not None:
                    i += r1.chars_consumed
                    if (r2 := _range_end(text, i)) is not None:
                        i += len(r2[0]) + r2[1].chars_consumed
            else:
                out.append(_span_qual(*new))
                i = m.end()
            continue
        end = _skip_quoted(text, i)
        if end is not None:
            out.append(text[i:end])
            i = end
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


# Maps a reference's two ends (the same match for a single cell) to new corners
# ``(c1, r1, c2, r2)``, or to None when the lines it covered were all deleted.
_RefMove = Callable[[RefMatch, RefMatch], "tuple[int, int, int, int] | None"]


def _on_grid(c1: int, r1: int, c2: int, r2: int) -> bool:
    return all(0 <= c < NCOL for c in (c1, c2)) and all(0 <= r < NROW for r in (r1, r2))


def _rewrite_refs_on_sheet(
    text: str,
    home_sheet: str,
    edited_sheet: str | None,
    move: _RefMove,
    whole_refs: bool = False,
) -> str | None:
    """Rewrite the references in ``text`` that resolve against ``edited_sheet``,
    or every reference when it is None.

    Returns the new text, or None when nothing moved. A reference ``move``
    deletes or moves off the grid becomes ``#REF!``, qualifier included.

    ``home_sheet`` is the sheet the formula lives on, which is what a bare
    reference resolves against; a reference carrying a qualifier resolves
    against that sheet instead. Inserting a row on one sheet must not move
    `Data!A2`, because Data's rows did not move -- the rule `_shift_names`
    already applies to named ranges. String literals are skipped, since prose
    is shaped like a reference.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    changed = False

    def take_whole(at: int, sheet: str, qual: str) -> tuple[int, bool] | None:
        """Like ``take_refs`` for `B:B` and `1:1`, or None if there is none at ``at``."""
        w = whole_range(text, at)
        if w is None:
            return None
        kind, (a, b, abs_a, abs_b, sep), end_at = w
        cols = kind == COLRANGE
        if cols:
            m1, end = RefMatch(0, a, 0, abs_a, 1), RefMatch(0, b, NROW - 1, abs_b, 1)
        else:
            m1, end = RefMatch(0, 0, a, 1, abs_a), RefMatch(0, NCOL - 1, b, 1, abs_b)
        rect = (m1.col, m1.row, end.col, end.row)
        hit = edited_sheet is None or sheet.casefold() == edited_sheet.casefold()
        new = move(m1, end) if hit else rect
        # Only the columns of `B:B` move, and only the rows of `1:1`.
        if new is not None:
            new = (new[0], 0, new[2], NROW - 1) if cols else (0, new[1], NCOL - 1, new[3])
        if new is None or (new != rect and not _on_grid(*new)):
            out.append("#REF!")
            return end_at, True
        lo, hi = (new[0], new[2]) if cols else (new[1], new[3])
        if (lo > hi) != (a > b):
            lo, hi, abs_a, abs_b = hi, lo, abs_b, abs_a
        name = col_name if cols else (lambda k: str(k + 1))
        out.append(f"{qual}{'$' * abs_a}{name(lo)}{sep}{'$' * abs_b}{name(hi)}")
        return end_at, new != rect

    def take_refs(at: int, sheet: str, qual: str) -> tuple[int, bool]:
        """Consume a reference at ``at``, plus the ``:ref`` completing a range
        so a qualifier governs both ends, and append it after ``qual``."""
        if whole_refs:
            taken = take_whole(at, sheet, qual)
            if taken is not None:
                return taken
        m1 = _ref_at(text, at)
        if m1 is None:
            if qual:
                out.append(qual)
                return at, False
            out.append(text[at])
            return at + 1, False
        at += m1.chars_consumed
        ended = _range_end(text, at)
        sep, m2 = ended if ended is not None else (":", None)
        end = m2 if m2 is not None else m1
        rect = (m1.col, m1.row, end.col, end.row)
        hit = edited_sheet is None or sheet.casefold() == edited_sheet.casefold()
        new = move(m1, end) if hit else rect
        if m2 is not None:
            at += len(sep) + m2.chars_consumed
        if new is None or (new != rect and not _on_grid(*new)):
            out.append("#REF!")
            return at, True
        c1, r1, c2, r2 = new
        ac1, ar1, ac2, ar2 = m1.abs_col, m1.abs_row, end.abs_col, end.abs_row
        # A swap can reverse a range; put back the order it was written in.
        if (c1 > c2) != (rect[0] > rect[2]):
            c1, c2, ac1, ac2 = c2, c1, ac2, ac1
        if (r1 > r2) != (rect[1] > rect[3]):
            r1, r2, ar1, ar2 = r2, r1, ar2, ar1
        out.append(qual + _emitref(c1, r1, ac1, ar1))
        if m2 is not None:
            out.append(sep + _emitref(c2, r2, ac2, ar2))
        return at, new != rect

    while i < n:
        if i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_."):
            out.append(text[i])  # inside a name: `LOG10`, `Sheet1`
            i += 1
            continue
        # A 3D reference moves with a copy, not with an edit to one sheet.
        sp = _span_at(text, i) if whole_refs else None
        if sp:
            i, moved = take_refs(sp.end(), _SPAN_SHEET, sp.group(0))
            changed = changed or moved
            continue
        # The qualifier is matched before `_skip_quoted`, or a quoted sheet
        # name would be mistaken for a string literal and its reference left
        # to resolve against the wrong sheet.
        q = _SHEET_QUAL_RE.match(text, i)
        if q:
            quoted, bare = q.group(1), q.group(2)
            sheet = bare if quoted is None else quoted.replace("''", "'")
            i, moved = take_refs(q.end(), sheet, q.group(0))
            changed = changed or moved
            continue
        end = _skip_quoted(text, i)
        if end is not None:
            out.append(text[i:end])
            i = end
            continue
        i, moved = take_refs(i, home_sheet, "")
        changed = changed or moved

    return "".join(out) if changed else None


def _has_ref_error(text: str) -> bool:
    """Whether ``text`` holds a ``#REF!`` outside string literals."""
    i = 0
    while i < len(text):
        end = _skip_quoted(text, i)
        if end is not None:
            i = end
        elif text.startswith("#REF!", i):
            return True
        else:
            i += 1
    return False


def adjust_refs(text: str, dcol: int, drow: int, whole_refs: bool = False) -> str:
    """Shift every relative cell reference in ``text`` by ``(dcol, drow)``.

    Absolute (``$``-prefixed) columns/rows are left unchanged. A reference
    shifted off the grid becomes ``#REF!``, as in Excel. Used both by
    replicate (copy a formula across the grid) and by the frontends' paste, so
    the two share one definition of reference adjustment. ``whole_refs`` also
    shifts `B:B`, `1:1` and 3D references (`Jan:Mar!B2`); it is off for PYTHON
    mode, where `x[1:2]` is a slice.
    """

    def move(a: RefMatch, b: RefMatch) -> tuple[int, int, int, int]:
        return (
            a.col if a.abs_col else a.col + dcol,
            a.row if a.abs_row else a.row + drow,
            b.col if b.abs_col else b.col + dcol,
            b.row if b.abs_row else b.row + drow,
        )

    new = _rewrite_refs_on_sheet(text, "", None, move, whole_refs)
    return text if new is None else new


def _expand_ranges(expr: str, extent: Callable[[], tuple[int, int]] | None = None) -> str:
    """Expand A1:B3 range syntax into Vec([A1,A2,...]) calls. With ``extent``,
    which gives the last used (col, row), a range over `TRIM_CELLS` cells
    stops there."""
    from .formula.evaluator import TRIM_CELLS

    result = []
    i = 0
    while i < len(expr):
        end = _skip_quoted(expr, i)
        if end is not None:
            result.append(expr[i:end])  # `"A1:B2"` is text, not a range
            i = end
            continue
        r1 = _ref_at(expr, i)
        if r1:
            n1, c1, row1, _, _ = r1
            if i + n1 < len(expr) and expr[i + n1] == ":":
                r2 = _ref_at(expr, i + n1 + 1)
                if r2:
                    n2, c2, row2, _, _ = r2
                    # Normalise B1:A1 -> A1:B1. Matches Excel, which treats
                    # A1:B3 and B3:A1 as identical ranges.
                    if c1 > c2:
                        c1, c2 = c2, c1
                    if row1 > row2:
                        row1, row2 = row2, row1
                    if extent and (c2 - c1 + 1) * (row2 - row1 + 1) > TRIM_CELLS:
                        ec, er = extent()
                        c2, row2 = min(c2, max(c1, ec)), min(row2, max(row1, er))
                    cells = []
                    for r in range(row1, row2 + 1):
                        for c in range(c1, c2 + 1):
                            cells.append(cellname(c, r))
                    result.append("Vec([" + ",".join(cells) + "])")
                    i += n1 + 1 + n2
                    continue
        result.append(expr[i])
        i += 1
    return "".join(result)


# File types `pdload` and `pdsave` accept; no extension means CSV.
_PD_EXTS = frozenset({"", ".csv", ".txt", ".tsv", ".tab", ".json"})


def label_value(text: str) -> str:
    """A label's value: its source text less one leading ``"``, the label marker."""
    return text[1:] if text.startswith('"') else text


def _constant(t: str) -> tuple[str, Any, str | None, Any] | None:
    """A typed `TRUE`, `FALSE` or error code as ``(text, val, sval, err)``, else None.

    Excel keeps these as a logical or an error value, not as text.
    """
    u = t.strip().upper()
    if u in ("TRUE", "FALSE"):
        return u, u == "TRUE", u, None
    # `#CALC!` and `#SPILL!` are no formula literal, but a file can hold them.
    if _ERROR_LIT_RE.fullmatch(u) or u in ("#CALC!", "#SPILL!"):
        err = parse_error_literal(u)
        if err is not None:
            return str(err), math.nan, None, err
    return None


def is_constant(cl: Cell) -> bool:
    """Whether ``cl`` holds a typed logical or error value."""
    return cl.type == NUM and (isinstance(cl.val, bool) or cl.err is not None)


def _label_text(t: str) -> str:
    """``setcell`` text that stores ``t`` as a label, verbatim."""
    reparses = parse_number(t.rstrip()) is not None or _constant(t) is not None
    return '"' + t if t.startswith(("=", '"')) or reparses else t


def _field_text(t: str) -> str:
    """``setcell`` text for a delimited-file field: a number, else a label.

    Never a formula. A field is data, and an evaluated one would run whatever
    the file's author wrote (CSV injection).
    """
    return t if parse_number(t.rstrip()) is not None else _label_text(t)


def _number_text(v: float) -> str:
    """Source text that ``setcell`` parses back to exactly ``v``."""
    return str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)


def _file_digest(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _write_atomic(filename: str, write: Callable[[str], object]) -> None:
    """Run ``write(tmp)`` on a new file beside ``filename``, then rename it over ``filename``.

    Raises on any failure and leaves ``filename`` untouched. ``tmp`` sits in a
    private directory, so scratch files a writer leaves on failure go with it.
    """
    target = os.path.realpath(filename)
    head, base = os.path.split(target)
    tmpdir = tempfile.mkdtemp(prefix=f".{base}.", dir=head)
    tmp = os.path.join(tmpdir, base)
    try:
        # 0o666 lets the umask set a new file's mode, as open() would.
        os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
        write(tmp)
        with contextlib.suppress(FileNotFoundError):
            os.chmod(tmp, stat.S_IMODE(os.stat(target).st_mode))
        # Windows fsync needs a writable handle; "rb" fails with EBADF there.
        with open(tmp, "r+b") as f:
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _xlsx_read_cells(
    filename: str,
) -> tuple[list[str], list[tuple[Any, ...]], int, dict[tuple[str, int, int], tuple[int, int]]]:
    """Read xlsx via the OpenXLSX-backed `_core.xlsx_read`.

    Returns ``(worksheet_names, cells, fallbacks, cse)``: every worksheet in
    workbook order, ``(sheet_name, col0, row0, kind, value, numfmt_code,
    numfmt_id, style)`` tuples, the count of shared or array formulas read as
    their cached value, and each legacy array formula's ``(rows, cols)``.
    Raises if the file cannot be read.

    The number format rides along because xlsx has no date type: a date is a
    serial wearing a date format, so the format is the only thing that says
    a column of floats is a column of dates.
    """
    from gridcalc import _core

    names, raw, fallbacks = _core.xlsx_read(filename)
    cells = [(*t[:4], _strip_xl_prefixes(t[4]), *t[5:]) if t[3] == "f" else t for t in raw]
    if not fallbacks:
        return list(names), cells, 0, {}
    formulas, covered, arrays = _xlsx_read_formula_xml(filename)
    out: list[tuple[Any, ...]] = []
    for t in cells:
        key = (t[0], t[1], t[2])
        if key in covered:
            continue  # inside an array formula's range: the anchor spills there
        text = formulas.pop(key, None)
        if t[3] == "z" and text is None:
            continue  # a formula OpenXLSX could not read, and the XML had none either
        if text is not None and t[3] != "f":
            t = (*t[:3], "F" if key in arrays else "f", text, *t[5:])
            fallbacks -= 1
        out.append(t)
    # A formula whose saved value was empty reached no tuple above.
    out += [
        (s, c, r, "F" if (s, c, r) in arrays else "f", text, "", 0, 0)
        for (s, c, r), text in formulas.items()
    ]
    cse = {k: v for k, v in arrays.items() if v is not None}
    return list(names), out, max(0, int(fallbacks) - len(formulas)), cse


# Excel stores a function newer than Excel 2007 as `_xlfn.NAME`, a few as
# `_xlfn._xlws.NAME`, a LAMBDA or LET parameter as `_xlpm.name`, and an
# optional LAMBDA parameter as `_xlop.name`. gridcalc lets any trailing
# argument be left out, so the import reads `_xlop.` as `_xlpm.`.
_XL_PREFIX_RE = re.compile(
    r"\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'|_xl(?:fn|ws|pm|op)\.", re.IGNORECASE
)


def _plain_column(name: str) -> bool:
    """Whether Excel writes ``name`` after `@` without a second pair of brackets."""
    return re.fullmatch(r"[A-Za-z0-9_]+", name) is not None


def _rename_struct_items(inner: str, renames: dict[str, str], qualified: bool) -> str:
    """The text inside a structured reference's brackets with each column in
    ``renames`` (keyed casefolded) renamed. Items like `#Data` are kept."""
    from .formula.lexer import escape_column
    from .formula.parser import _unescape_column

    lead, body = "", inner
    if body.lstrip().startswith("@"):
        k = len(body) - len(body.lstrip()) + 1
        lead, body = body[:k], body[k:]
    if body.strip() and not body.lstrip().startswith("["):  # one item: `T[Qty]`, `[@Qty]`
        new = renames.get(_unescape_column(body).casefold())
        if new is None or body.lstrip().startswith("#"):
            return inner
        item = escape_column(new)
        if lead and not _plain_column(new):
            item = f"[{item}]"  # `[@[two words]]`, as Excel writes it
        elif not lead and not qualified and not _BARE_NAME_RE.fullmatch(f"[{item}]"):
            item = f"[{item}]"  # `[[a*b]]`: a bare `[a*b]` would not lex
        return lead + item
    out: list[str] = []
    i = 0
    while i < len(body):
        if body[i] != "[":
            out.append(body[i])
            i += 1
            continue
        j = i + 1
        while j < len(body) and body[j] != "]":
            j += 2 if body[j] == "'" else 1
        item = body[i + 1 : j]
        new = (
            None if item.strip().startswith("#") else renames.get(_unescape_column(item).casefold())
        )
        out.append("[" + (item if new is None else escape_column(new)) + "]")
        i = j + 1
    return lead + "".join(out)


def _rename_table_columns(
    text: str, table: str, renames: dict[str, str], inside: bool
) -> str | None:
    """Formula ``text`` with ``table``'s columns renamed, or None if unchanged.
    ``inside`` says the formula is in that table, where `[@Qty]` names it."""
    from .formula import lexer as lx

    try:
        toks = lx.tokenize(text)
    except FormulaError:
        return None
    key = table.casefold()
    out, last = [], 0
    for t in toks:
        if t.kind != lx.STRUCT:
            continue
        name, inner = t.value
        if name is None and not inside or name is not None and name.casefold() != key:
            continue
        start = t.pos + (1 if name is None else len(name) + 1)
        new = _rename_struct_items(inner, renames, name is not None)
        if new != inner:
            out += [text[last:start], new]
            last = start + len(inner)
    return None if not out else "".join(out) + text[last:]


_TABLE_FORMULA_RE = re.compile(
    r"(<(calculatedColumnFormula|totalsRowFormula)\b[^>]*>)([^<]*)(</\2>)"
)


def _rename_xml_formula(m: re.Match[str], table: str, renames: dict[str, str], inside: bool) -> str:
    import html

    text = _rename_table_columns(html.unescape(m.group(3)), table, renames, inside)
    if text is None:
        return m.group(0)
    body = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return m.group(1) + body + m.group(4)


def _strip_xl_prefixes(text: str) -> str:
    """``text`` without Excel's file-format function prefixes, outside quotes.

    Excel stores the spill reference `A1#` as `_xlfn.ANCHORARRAY(A1)`; that
    becomes `A1#` again. A trim reference, `_xlfn._TRO_TRAILING(A:A)`, becomes
    `A:.A`.
    """
    if "_xl" not in text and "_XL" not in text:
        return text
    text = _XL_PREFIX_RE.sub(lambda m: m[0] if m[0][0] in "\"'" else "", text)
    upper = text.upper()
    if "_TRO_" in upper:
        text = _untrim_refs(text)
        upper = text.upper()
    if "ANCHORARRAY" not in upper:
        return text
    from .formula import lexer as lx

    try:
        toks = lx.tokenize(text)
    except FormulaError:
        return text
    edits: list[tuple[int, int, str]] = []
    for i, t in enumerate(toks[:-4]):
        if t.kind != lx.IDENT or str(t.value).upper() != "ANCHORARRAY":
            continue
        if toks[i + 1].kind != lx.LPAREN:
            continue
        j = i + 4 if toks[i + 2].kind == lx.IDENT and toks[i + 3].kind == lx.BANG else i + 2
        if j + 1 < len(toks) and toks[j].kind == lx.CELLREF and toks[j + 1].kind == lx.RPAREN:
            edits.append((t.pos, toks[i + 2].pos - t.pos, ""))
            edits.append((toks[j + 1].pos, 1, "#"))
    return _apply_edits(text, edits)


# Excel's file names for a trim reference, and the separator each one writes.
_TRIM_FILE_SEPS = {TRIM_FUNCS[mode]: sep for sep, mode in TRIM_SEPS.items() if mode}


def _untrim_refs(text: str) -> str:
    """``text`` with each `_TRO_TRAILING(A:A)` written as `A:.A`. A call over
    anything but a plain range is kept; it evaluates as the same function."""
    from .formula import lexer as lx

    try:
        toks = lx.tokenize(text)
    except FormulaError:
        return text
    edits: list[tuple[int, int, str]] = []
    for i, t in enumerate(toks):
        sep = _TRIM_FILE_SEPS.get(str(t.value).upper()) if t.kind == lx.IDENT else None
        if sep is None or toks[i + 1].kind != lx.LPAREN:
            continue
        j = i + 2
        if toks[j].kind == lx.IDENT and toks[j + 1].kind == lx.BANG:
            j += 2
        if toks[j].kind in (lx.COLRANGE, lx.ROWRANGE) and toks[j].value[4] == ":":
            colon, close = text.index(":", toks[j].pos), j + 1
        elif (
            toks[j].kind == lx.CELLREF
            and toks[j + 1].kind == lx.COLON
            and toks[j + 1].value == ":"
            and toks[j + 2].kind == lx.CELLREF
        ):
            colon, close = toks[j + 1].pos, j + 3
        else:
            continue
        if toks[close].kind != lx.RPAREN:
            continue
        edits += [(t.pos, toks[i + 2].pos - t.pos, ""), (colon, 1, sep), (toks[close].pos, 1, "")]
    return _apply_edits(text, edits)


def _apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    """``text`` with each ``(pos, length, replacement)`` applied; positions do not overlap."""
    for pos, length, new in sorted(edits, reverse=True):
        text = text[:pos] + new + text[pos + length :]
    return text


# The functions Excel stores under a prefix. Without it Excel reads the name as
# unknown and shows #NAME?. From XlsxWriter's future-function list.
_XLFN_NAMES = """
    REGEXEXTRACT REGEXREPLACE REGEXTEST SINGLE TRIMRANGE _TRO_LEADING _TRO_TRAILING _TRO_ALL
    ACOT ACOTH AGGREGATE ARABIC ARRAYTOTEXT BASE BETA.DIST BETA.INV BINOM.DIST
    BINOM.DIST.RANGE BINOM.INV BITAND BITLSHIFT BITOR BITRSHIFT BITXOR BYCOL BYROW
    CEILING.MATH CEILING.PRECISE CHISQ.DIST CHISQ.DIST.RT CHISQ.INV CHISQ.INV.RT
    CHISQ.TEST CHOOSECOLS CHOOSEROWS COMBINA CONCAT CONFIDENCE.NORM CONFIDENCE.T COT
    COTH COVARIANCE.P COVARIANCE.S CSC CSCH DAYS DECIMAL DROP ERF.PRECISE
    ERFC.PRECISE EXPAND EXPON.DIST F.DIST F.DIST.RT F.INV F.INV.RT F.TEST FILTERXML
    FLOOR.MATH FLOOR.PRECISE FORECAST.ETS FORECAST.ETS.CONFINT
    FORECAST.ETS.SEASONALITY FORECAST.ETS.STAT FORECAST.LINEAR FORMULATEXT GAMMA
    GAMMA.DIST GAMMA.INV GAMMALN.PRECISE GAUSS HSTACK HYPGEOM.DIST IFNA IFS IMCOSH
    IMCOT IMCSC IMCSCH IMSEC IMSECH IMSINH IMTAN ISFORMULA ISOMITTED ISOWEEKNUM
    LAMBDA LET LOGNORM.DIST LOGNORM.INV MAKEARRAY MAP MAXIFS MINIFS MODE.MULT
    MODE.SNGL MUNIT NEGBINOM.DIST NETWORKDAYS.INTL NORM.DIST NORM.INV NORM.S.DIST
    NORM.S.INV NUMBERVALUE PDURATION PERCENTILE.EXC PERCENTILE.INC PERCENTRANK.EXC
    PERCENTRANK.INC PERMUTATIONA PHI POISSON.DIST QUARTILE.EXC QUARTILE.INC
    QUERYSTRING RANDARRAY RANK.AVG RANK.EQ REDUCE RRI SCAN SEC SECH SEQUENCE SHEET
    SHEETS SKEW.P SORTBY STDEV.P STDEV.S SWITCH T.DIST T.DIST.2T T.DIST.RT T.INV
    T.INV.2T T.TEST TAKE TEXTAFTER TEXTBEFORE TEXTJOIN TEXTSPLIT TOCOL TOROW UNICHAR
    UNICODE UNIQUE VALUETOTEXT VAR.P VAR.S VSTACK WEBSERVICE WEIBULL.DIST
    WORKDAY.INTL WRAPCOLS WRAPROWS XLOOKUP XMATCH XOR Z.TEST
"""
_XL_PREFIXES: dict[str, str] = {name: "_xlfn." for name in _XLFN_NAMES.split()}
_XL_PREFIXES.update({"FILTER": "_xlfn._xlws.", "SORT": "_xlfn._xlws."})
_TRIM_FILE_NAMES = {sep: name for name, sep in _TRIM_FILE_SEPS.items()}


def _add_xl_prefixes(text: str) -> str:
    """``text`` with the prefixes Excel stores: the inverse of ``_strip_xl_prefixes``.

    A LET or LAMBDA parameter takes `_xlpm.` where it is declared and wherever
    it is in scope, and `A1#` becomes `_xlfn.ANCHORARRAY(A1)`. Text that does
    not tokenize is returned unchanged.
    """
    from .formula import lexer as lx

    try:
        toks = lx.tokenize(text)
    except FormulaError:
        return text
    edits: list[tuple[int, int, str]] = []
    # One frame per open paren or brace: [function, argument index, at the
    # argument's first token, parameter names in scope].
    frames: list[list[Any]] = [[None, 0, True, frozenset()]]
    i = 0
    while i < len(toks):
        t = toks[i]
        top = frames[-1]
        if t.kind == lx.IDENT and not (i and toks[i - 1].kind == lx.DOT):
            j = i
            while toks[j + 1].kind == lx.DOT and toks[j + 2].kind == lx.IDENT:
                j += 2
            name = ".".join(str(toks[k].value) for k in range(i, j + 1, 2)).upper()
            nxt = toks[j + 1].kind
            params = top[3]
            if nxt == lx.LPAREN:
                if name in params:
                    edits.append((t.pos, 0, "_xlpm."))
                elif name in _XL_PREFIXES:
                    edits.append((t.pos, 0, _XL_PREFIXES[name]))
                top[2] = False
                frames.append([name, 0, True, params])
                i = j + 2
                continue
            declares = top[2] and nxt == lx.COMMA and i == j
            if declares and (top[0] == "LAMBDA" or (top[0] == "LET" and top[1] % 2 == 0)):
                top[3] = params | {name}
                edits.append((t.pos, 0, "_xlpm."))
            elif nxt != lx.BANG and i == j and name in params:
                edits.append((t.pos, 0, "_xlpm."))
            top[2] = False
            i = j + 1
            continue
        if t.kind in (lx.COLRANGE, lx.ROWRANGE) and t.value[4] != ":":
            start = toks[i - 2].pos if i >= 2 and toks[i - 1].kind == lx.BANG else t.pos
            sep = t.value[4]
            colon = text.index(sep, t.pos)
            name = _TRIM_FILE_NAMES[sep]
            edits += [(start, 0, f"_xlfn.{name}("), (colon, len(sep), ":")]
            edits.append((whole_range(text, t.pos)[2], 0, ")"))  # type: ignore[index]
            top[2] = False
        elif t.kind == lx.CELLREF and toks[i + 2 : i + 3] and toks[i + 1].kind == lx.COLON:
            sep = toks[i + 1].value
            if sep != ":" and toks[i + 2].kind == lx.CELLREF:
                start = toks[i - 2].pos if i >= 2 and toks[i - 1].kind == lx.BANG else t.pos
                end = toks[i + 2].pos + refabs(text[toks[i + 2].pos :]).chars_consumed  # type: ignore[union-attr]
                edits += [(start, 0, f"_xlfn.{_TRIM_FILE_NAMES[sep]}(")]
                edits += [(toks[i + 1].pos, len(sep), ":"), (end, 0, ")")]
                i += 3
                top[2] = False
                continue
            top[2] = False
        elif t.kind == lx.CELLREF and toks[i + 1].kind == lx.HASH:
            start = toks[i - 2].pos if i >= 2 and toks[i - 1].kind == lx.BANG else t.pos
            edits.append((start, 0, "_xlfn.ANCHORARRAY("))
            edits.append((toks[i + 1].pos, 1, ")"))
            top[2] = False
        elif t.kind in (lx.LPAREN, lx.LBRACE):
            top[2] = False
            frames.append([None, 0, True, top[3]])
        elif t.kind in (lx.RPAREN, lx.RBRACE) and len(frames) > 1:
            frames.pop()
        elif t.kind in (lx.COMMA, lx.SEMI):
            top[1] += 1
            top[2] = True
        else:
            top[2] = False
        i += 1
    return _apply_edits(text, edits)


def _xlsx_read_formula_xml(
    filename: str,
) -> tuple[dict[tuple[str, int, int], str], set[Any], dict[Any, tuple[int, int] | None]]:
    """Shared and array formulas, read from the sheet XML. Never raises.

    OpenXLSX gives such a cell only its saved value. A shared formula's text
    is stored once, on its first cell; each other cell holds that text with
    relative references shifted by the offset. Returns ``{(sheet, col, row):
    text}``, the cells inside a multi-cell array formula other than its
    top-left, where the formula spills, and the cells holding an array formula,
    each mapped to its ``(rows, cols)`` when it is a legacy array formula: one
    without the dynamic-array flag `cm`.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    formulas: dict[tuple[str, int, int], str] = {}
    covered: set[tuple[str, int, int]] = set()
    arrays: dict[tuple[str, int, int], tuple[int, int] | None] = {}
    budget = MAX_ARRAY_CELLS  # covered cells across the file
    root = _xlsx_workbook_xml(filename)
    if root is None:
        return formulas, covered, arrays
    try:
        with zipfile.ZipFile(filename) as z:
            for name, part in _xlsx_sheet_parts(z, root).items():
                masters: dict[str, tuple[int, int, str]] = {}
                shared: list[tuple[int, int, str]] = []
                with z.open(part) as f:
                    for _, el in ET.iterparse(f):  # noqa: S314 -- see _xlsx_workbook_xml
                        if el.tag != f"{_XLSX_NS}c":
                            continue
                        fe = el.find(f"{_XLSX_NS}f")
                        at = ref(el.get("r", ""))
                        kind = None if fe is None else fe.get("t")
                        if fe is None or at is None or kind not in ("shared", "array"):
                            el.clear()
                            continue
                        _, c, r = at
                        text = _strip_xl_prefixes(fe.text or "")
                        if kind == "array":
                            formulas[(name, c, r)] = "=" + text
                            span = _parse_defined_ref(f"x!{fe.get('ref', '')}")
                            arrays[(name, c, r)] = (
                                (span[4] - span[2] + 1, span[3] - span[1] + 1)
                                if span is not None and el.get("cm") is None
                                else None
                            )
                            n = (
                                0
                                if span is None
                                else (span[3] - span[1] + 1) * (span[4] - span[2] + 1)
                            )
                            # A crafted `ref` could name billions of cells; past the
                            # budget the formula keeps no range and gives #NUM!.
                            if span is not None and n <= budget:
                                budget -= n
                                _, c1, r1, c2, r2 = span
                                covered |= {
                                    (name, cc, rr)
                                    for rr in range(r1, r2 + 1)
                                    for cc in range(c1, c2 + 1)
                                    if (cc, rr) != (c, r)
                                }
                        elif fe.text:
                            masters[fe.get("si", "")] = (c, r, text)
                            formulas[(name, c, r)] = "=" + text
                        else:
                            shared.append((c, r, fe.get("si", "")))
                        el.clear()
                for c, r, si in shared:
                    if si in masters:
                        mc, mr, text = masters[si]
                        formulas[(name, c, r)] = adjust_refs("=" + text, c - mc, r - mr, True)
    except (KeyError, zipfile.BadZipFile, OSError, ET.ParseError):
        return {}, set(), {}
    return formulas, covered, arrays


def _parse_defined_ref(text: str) -> tuple[str, int, int, int, int] | None:
    """Parse a defined-name target like ``Data!$B$2:$B$4`` or
    ``'My Sheet'!$A$1`` into ``(sheet, c1, r1, c2, r2)`` (0-based inclusive).

    Returns None for anything that is not a single-area cell/range on one
    sheet -- constants, formulas, and multi-area unions are skipped, since
    gridcalc's named ranges model only a rectangle on a sheet.
    """
    if "!" not in text or "," in text or "(" in text:
        return None
    sheet_part, _, ref_part = text.rpartition("!")
    sheet = sheet_part.strip()
    if len(sheet) >= 2 and sheet[0] == "'" and sheet[-1] == "'":
        sheet = sheet[1:-1].replace("''", "'")
    if not sheet:
        return None
    ref_part = ref_part.replace("$", "")
    lo, _, hi = ref_part.partition(":")
    hi = hi or lo
    a = ref(lo)
    b = ref(hi)
    if a is None or b is None or a[0] != len(lo) or b[0] != len(hi):
        return None  # `Inputs!$B$6*2` is a formula, not the cell
    _, c1, r1 = a
    _, c2, r2 = b
    return sheet, min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2)


# A reference into another workbook: `[1]Data!A1`, `'[2]My Data'!B2`.
_EXTERNAL_RE = re.compile(r"\[\d+\]")


def _xlsx_value(kind: str, text: str) -> Any:
    """A saved `<v>` of cell type ``kind`` as its value; None if unreadable."""
    if kind == "e":
        return parse_error_literal(text)
    if kind == "b":
        return text == "1"
    if kind in ("str", "s", "inlineStr"):
        return text
    return parse_number(text)


_LinkPart = tuple[bytes, bytes | None]  # an externalLink part and its relationships


def _xlsx_read_links(
    filename: str, root: Any
) -> tuple[dict[str, dict[tuple[int, int], Any]], list[_LinkPart]]:
    """The cells Excel cached from each linked workbook, keyed by sheet as a
    formula names it (`[1]Data`), and the link parts in `[N]` order to write
    back. A sheet with no cached cell is left out, so its formulas keep the
    values Excel saved. The parts are empty when one is missing, since `[N]`
    could then not be kept. Never raises."""
    import posixpath
    import xml.etree.ElementTree as ET
    import zipfile

    out: dict[str, dict[tuple[int, int], Any]] = {}
    raw: list[_LinkPart] = []
    refs = None if root is None else root.find(f"{_XLSX_NS}externalReferences")
    if refs is None:
        return out, raw
    try:
        with zipfile.ZipFile(filename) as z:
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))  # noqa: S314
            targets = {
                rel.get("Id"): rel.get("Target", "")
                for rel in rels.findall(f"{_XLSX_PKG_REL_NS}Relationship")
            }
            # `[N]` is the link's 1-based place in `<externalReferences>`.
            for n, el in enumerate(refs.findall(f"{_XLSX_NS}externalReference"), 1):
                target = targets.get(el.get(f"{_XLSX_REL_NS}id"), "")
                part = target[1:] if target.startswith("/") else "xl/" + target
                if not target or part not in z.namelist():
                    continue
                head, tail = posixpath.split(part)
                rels_part = f"{head}/_rels/{tail}.rels"
                xml = z.read(part)
                raw.append((xml, z.read(rels_part) if rels_part in z.namelist() else None))
                book = ET.fromstring(xml).find(f"{_XLSX_NS}externalBook")  # noqa: S314
                if book is None:
                    continue
                names = [sn.get("val", "") for sn in book.iter(f"{_XLSX_NS}sheetName")]
                for data in book.iter(f"{_XLSX_NS}sheetData"):
                    sid = int(data.get("sheetId", "-1"))
                    cells: dict[tuple[int, int], Any] = {}
                    for cell in data.iter(f"{_XLSX_NS}cell"):
                        at, v = ref(cell.get("r", "")), cell.find(f"{_XLSX_NS}v")
                        if at is not None and v is not None:
                            val = _xlsx_value(cell.get("t", "n"), v.text or "")
                            if val is not None:
                                cells[(at[1], at[2])] = val
                    if cells and 0 <= sid < len(names):
                        out[f"[{n}]{names[sid]}"] = cells
    except (KeyError, OSError, ValueError, ET.ParseError, zipfile.BadZipFile):
        return {}, []
    if len(raw) != len(refs.findall(f"{_XLSX_NS}externalReference")):
        raw = []
    return out, raw


def _link_cell(v: Any) -> Cell:
    """A read-only cell holding a value cached from another workbook."""
    cl = Cell()
    if isinstance(v, str):
        cl.type, cl.text = LABEL, '"' + v
        return cl
    cl.type = NUM
    if isinstance(v, ExcelErrorType):
        cl.text, cl.val, cl.err = str(v), math.nan, v
    elif isinstance(v, bool):
        cl.text = cl.sval = "TRUE" if v else "FALSE"
        cl.val = v
    else:
        cl.val = float(v)
        cl.text = _number_text(cl.val)
    return cl


def _xlsx_read_saved_values(
    filename: str, root: Any, keys: set[tuple[str, int, int]]
) -> dict[tuple[str, int, int], Any]:
    """The values Excel saved for the formula cells ``keys``. Never raises."""
    import xml.etree.ElementTree as ET
    import zipfile

    out: dict[tuple[str, int, int], Any] = {}
    if not keys or root is None:
        return out
    wanted = {s for s, _, _ in keys}
    try:
        with zipfile.ZipFile(filename) as z:
            for sheet, part in _xlsx_sheet_parts(z, root).items():
                if sheet not in wanted:
                    continue
                with z.open(part) as f:
                    for _, el in ET.iterparse(f):  # noqa: S314 -- see _xlsx_workbook_xml
                        if el.tag != f"{_XLSX_NS}c":
                            continue
                        at = ref(el.get("r", ""))
                        v = el.find(f"{_XLSX_NS}v")
                        if at is not None and v is not None and (sheet, at[1], at[2]) in keys:
                            val = _xlsx_value(el.get("t", "n"), v.text or "")
                            if val is not None:
                                out[(sheet, at[1], at[2])] = val
                        el.clear()
    except (KeyError, OSError, ValueError, zipfile.BadZipFile):
        return {}
    return out


# Excel saves `#SPILL!` and `#CALC!` as `#VALUE!` with a `vm` index into
# xl/metadata.xml, which points at an `_error` rich value holding the real
# `errorType`: ERROR.TYPE minus 1, of which gridcalc has these two.
_RICH_ERRORS = {8: "#SPILL!", 13: "#CALC!"}
_XLSX_RD_NS = "{http://schemas.microsoft.com/office/spreadsheetml/2017/richdata}"


def _xlsx_rich_errors(filename: str, root: Any) -> dict[tuple[str, int, int], str]:
    """Each error cell whose rich value names `#SPILL!` or `#CALC!`. Never raises."""
    import xml.etree.ElementTree as ET
    import zipfile

    out: dict[tuple[str, int, int], str] = {}
    if root is None:
        return out
    try:
        with zipfile.ZipFile(filename) as z:
            if "xl/richData/rdrichvalue.xml" not in z.namelist():
                return out
            # noqa justification: see _xlsx_workbook_xml.
            structs = ET.fromstring(z.read("xl/richData/rdrichvaluestructure.xml"))  # noqa: S314
            where: dict[int, int] = {}  # structure index -> position of errorType
            for i, s in enumerate(structs.findall(f"{_XLSX_RD_NS}s")):
                keys = [k.get("n") for k in s.findall(f"{_XLSX_RD_NS}k")]
                if s.get("t") == "_error" and "errorType" in keys:
                    where[i] = keys.index("errorType")
            values = ET.fromstring(z.read("xl/richData/rdrichvalue.xml"))  # noqa: S314
            rich: list[str | None] = []  # rich value index -> error text
            for rv in values.findall(f"{_XLSX_RD_NS}rv"):
                vs = [v.text or "" for v in rv.findall(f"{_XLSX_RD_NS}v")]
                pos = where.get(int(rv.get("s", "-1")))
                code = vs[pos] if pos is not None and pos < len(vs) else ""
                rich.append(_RICH_ERRORS.get(int(code)) if code.isdigit() else None)
            meta = ET.fromstring(z.read("xl/metadata.xml"))  # noqa: S314
            types = meta.find(f"{_XLSX_NS}metadataTypes")
            names = [t.get("name") for t in ([] if types is None else types)]
            future: list[str | None] = []  # XLRICHVALUE block index -> error text
            for fm in meta.findall(f"{_XLSX_NS}futureMetadata"):
                if fm.get("name") == "XLRICHVALUE":
                    for rvb in fm.iter(f"{_XLSX_RD_NS}rvb"):
                        i = int(rvb.get("i", "-1"))
                        future.append(rich[i] if 0 <= i < len(rich) else None)
            vm: list[str | None] = []  # `vm` - 1 -> error text
            block = meta.find(f"{_XLSX_NS}valueMetadata")
            for bk in [] if block is None else block.findall(f"{_XLSX_NS}bk"):
                rc = bk.find(f"{_XLSX_NS}rc")
                t, v = (-1, -1) if rc is None else (int(rc.get("t", "0")), int(rc.get("v", "-1")))
                ok = 1 <= t <= len(names) and names[t - 1] == "XLRICHVALUE"
                vm.append(future[v] if ok and 0 <= v < len(future) else None)
            if not any(vm):
                return out
            for sheet, part in _xlsx_sheet_parts(z, root).items():
                with z.open(part) as f:
                    for _, el in ET.iterparse(f):  # noqa: S314
                        if el.tag != f"{_XLSX_NS}c":
                            continue
                        idx, at = el.get("vm"), ref(el.get("r", ""))
                        if el.get("t") == "e" and idx and idx.isdigit() and at is not None:
                            text = vm[int(idx) - 1] if 1 <= int(idx) <= len(vm) else None
                            if text is not None:
                                out[(sheet, at[1], at[2])] = text
                        el.clear()
    except (KeyError, OSError, ValueError, zipfile.BadZipFile, ET.ParseError):
        return {}
    return out


_Layout = tuple[list[tuple[int, int, int, int]], dict[int, float], set[int], str | None]


def _xlsx_read_formatting(
    filename: str, root: Any
) -> tuple[tuple[str, float] | None, dict[str, dict[tuple[int, int], XStyle]], dict[str, _Layout]]:
    """The default font, each sheet's cells with an `XStyle` (blank ones
    included), and each sheet's merges and row heights, reading every part
    once. Never raises."""
    import zipfile

    from . import xlsx_styles

    styled: dict[str, dict[tuple[int, int], XStyle]] = {}
    layout: dict[str, _Layout] = {}
    if root is None:
        return None, styled, layout
    try:
        with zipfile.ZipFile(filename) as z:
            names = set(z.namelist())
            styles_xml = z.read("xl/styles.xml") if "xl/styles.xml" in names else None
            # Not `xl/theme/_rels/...`, which sorts first when present.
            themes = sorted(n for n in names if re.fullmatch(r"xl/theme/theme\d+\.xml", n))
            styles = xlsx_styles.read_styles(styles_xml, z.read(themes[0]) if themes else None)
            font = xlsx_styles.default_font(styles_xml) if styles_xml else None
            for sheet, part in _xlsx_sheet_parts(z, root).items():
                if part not in names:
                    continue
                data = z.read(part)
                layout[sheet] = (*xlsx_styles.read_layout(data), *xlsx_styles.read_hidden(data))
                if not any(styles):
                    continue
                found = styled[sheet] = {}
                for pos, xi in xlsx_styles.read_cell_xfs(data).items():
                    st = styles[xi] if xi < len(styles) else None
                    if st is not None:
                        found[pos] = st
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None, {}, {}  # ET.ParseError is a ValueError
    return font, styled, layout


_XLSX_APP_RE = re.compile(rb"<Application>([^<]*)</Application>")
# When OpenXLSX's template was last saved. Its files keep this date.
_XLSX_TEMPLATE_DATE = b"2019-08-16T00:34:26Z"
_XLSX_TEMPLATE_CREATED = "2019-08-16T00:34:14Z"
_XLSX_CORE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<cp:coreProperties '
    'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">%s</cp:coreProperties>'
)


def _xlsx_read_origin(filename: str) -> tuple[str, str]:
    """The xlsx's author and creation date, "" for each it lacks. Never raises.

    Both are "" when they are the OpenXLSX template's, as gridcalc up to 0.16 left them.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    try:
        with zipfile.ZipFile(filename) as z:
            root = ET.fromstring(z.read("docProps/core.xml"))  # noqa: S314 -- as in _xlsx_workbook_xml
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError):
        return "", ""
    creator = root.findtext("{http://purl.org/dc/elements/1.1/}creator") or ""
    created = (root.findtext("{http://purl.org/dc/terms/}created") or "").strip()
    return ("", "") if created == _XLSX_TEMPLATE_CREATED else (creator, created)


def _xlsx_core_xml(creator: str, created: str) -> bytes:
    """``docProps/core.xml`` with the author and creation date that are known."""
    fields = f"<dc:creator>{html.escape(creator, quote=False)}</dc:creator>" if creator else ""
    if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+(Z|[+-]\d\d:\d\d)", created):
        fields += f'<dcterms:created xsi:type="dcterms:W3CDTF">{created}</dcterms:created>'
    return (_XLSX_CORE % fields).encode()


def _xlsx_saved_by(filename: str) -> str:
    """The application that last saved the xlsx, or "" if the file does not say.

    gridcalc up to 0.16 left the template's claim to be Excel, so the date tells.
    """
    import zipfile

    try:
        with zipfile.ZipFile(filename) as z:
            names = z.namelist()
            if "docProps/core.xml" in names and _XLSX_TEMPLATE_DATE in z.read("docProps/core.xml"):
                return "gridcalc"
            m = (
                _XLSX_APP_RE.search(z.read("docProps/app.xml"))
                if "docProps/app.xml" in names
                else None
            )
    except (OSError, zipfile.BadZipFile):
        return ""
    return html.unescape(m.group(1).decode("utf-8", "replace")).strip() if m else ""


def _xlsx_workbook_xml(filename: str) -> Any:
    """The root of the xlsx zip's ``xl/workbook.xml``, or None if unreadable.

    OpenXLSX exposes neither defined names nor the date system, so both are
    read here. Never raises.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    try:
        with zipfile.ZipFile(filename) as z, z.open("xl/workbook.xml") as f:
            # noqa justification: `filename` is an xlsx the user explicitly
            # chose to open; the C++ reader already parses all of its XML, so
            # reading one more member here adds no attack surface.
            return ET.parse(f).getroot()  # noqa: S314
    except (KeyError, zipfile.BadZipFile, OSError, ET.ParseError):
        return None


_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _xlsx_date1904(root: Any) -> bool:
    """Whether the workbook counts date serials from 1904 (old Mac Excel)."""
    pr = None if root is None else root.find(f"{_XLSX_NS}workbookPr")
    return pr is not None and pr.get("date1904", "").lower() in ("1", "true")


def iterate_setting(count: Any, delta: Any) -> tuple[int, float] | None:
    """``(count, delta)`` within Excel's limits, or None if either is invalid."""
    try:
        n, d = int(count), float(delta)
    except (TypeError, ValueError, OverflowError):
        return None
    return (n, d) if 1 <= n <= 32767 and math.isfinite(d) and d >= 0 else None


def _xlsx_iterate(root: Any) -> tuple[int, float] | None:
    """The workbook's iterative-calculation setting from ``calcPr``, or None if off."""
    pr = None if root is None else root.find(f"{_XLSX_NS}calcPr")
    if pr is None or pr.get("iterate", "").lower() not in ("1", "true"):
        return None
    return iterate_setting(pr.get("iterateCount", "100"), pr.get("iterateDelta", "0.001"))


def _xlsx_iterate_patch(data: bytes, iterate: tuple[int, float]) -> bytes:
    """Turn on iterative calculation in the ``calcPr`` of an ``xl/workbook.xml``."""
    if data.count(b"<calcPr") != 1 or b"iterate" in data:
        raise ValueError("unexpected xl/workbook.xml layout; iteration setting not written")
    attrs = f' iterate="1" iterateCount="{iterate[0]}" iterateDelta="{iterate[1]!r}"'
    return data.replace(b"<calcPr", b"<calcPr" + attrs.encode())


def _xlsx_local_sheet(root: Any, lid: str | None) -> str | None:
    """The sheet a ``localSheetId`` names. It indexes every ``<sheet>`` in
    ``workbook.xml``, chart sheets included, so gridcalc's sheet list cannot."""
    if root is None or lid is None or not lid.isdigit():
        return None
    sheets = root.find(f"{_XLSX_NS}sheets")
    els = [] if sheets is None else sheets.findall(f"{_XLSX_NS}sheet")
    return els[int(lid)].get("name") if int(lid) < len(els) else None


def _xlsx_read_defined_names(
    root: Any, sheet_order: list[str]
) -> list[tuple[str, str | None, int, int, int, int, str | None]]:
    """Read simple cell/range defined names from a parsed ``xl/workbook.xml``.
    Returns ``(name, sheet, c1, r1, c2, r2, scope)`` tuples; ``scope`` is the
    sheet a ``localSheetId`` name belongs to. Built-in names
    (``_xlnm.*``) and non-reference names are skipped. A name defined locally
    on every sheet with the same rectangle on that sheet -- what
    ``_xlsx_defined_names_xml`` writes for a sheet-less name -- comes back
    with ``sheet`` None. Never raises -- a malformed or name-less workbook
    yields an empty list."""
    out: list[tuple[str, str | None, int, int, int, int, str | None]] = []
    container = None if root is None else root.find(f"{_XLSX_NS}definedNames")
    if container is None:
        return out
    local: dict[str, dict[int, tuple[str, int, int, int, int]]] = {}
    for el in container.findall(f"{_XLSX_NS}definedName"):
        name = el.get("name", "")
        if not name or name.startswith("_xlnm."):
            continue
        parsed = _parse_defined_ref((el.text or "").strip())
        if parsed is None or parsed[0] not in sheet_order:
            continue  # a formula, or another workbook's range: a formula name
        lid = el.get("localSheetId")
        own = _xlsx_local_sheet(root, lid)
        if own in sheet_order:
            local.setdefault(name, {})[sheet_order.index(own)] = parsed
        elif lid is None:
            out.append((name, *parsed, None))
    global_names = {row[0] for row in out}
    for name, by_id in local.items():
        rects = {p[1:] for p in by_id.values()}
        if (
            name not in global_names
            and sheet_order
            and set(by_id) == set(range(len(sheet_order)))
            and len(rects) == 1
            and all(by_id[i][0] == sh for i, sh in enumerate(sheet_order))
        ):
            out.append((name, None, *rects.pop(), None))
        else:
            out.extend(
                (name, *p, sheet_order[i] if i < len(sheet_order) else None)
                for i, p in by_id.items()
            )
    return out


def _xlsx_read_formula_names(
    root: Any, taken: set[str], sheets: list[str]
) -> list[tuple[str, str, str | None]]:
    """``(name, "=formula")`` for each defined name that is not a rectangle on
    one of ``sheets``: a formula, or a range in another workbook
    (`[1]Data!$A$1`) or on a sheet the file lacks, kept as written.

    Returns ``(name, "=formula", scope)``; ``taken`` holds the keys
    (`NamedRange.key`) already read as rectangles. Never raises.
    """
    container = None if root is None else root.find(f"{_XLSX_NS}definedNames")
    if container is None:
        return []
    found: dict[tuple[str, str | None], str] = {}
    for el in container.findall(f"{_XLSX_NS}definedName"):
        name = el.get("name", "")
        text = (el.text or "").strip()
        lid = el.get("localSheetId")
        scope = _xlsx_local_sheet(root, lid)
        if lid is not None and scope not in sheets:
            continue  # scoped to a chart sheet, or to a sheet the file lacks
        key = f"{scope}!{name}" if scope else name
        if not name or name.startswith("_xlnm.") or not text or key in taken:
            continue
        parsed = _parse_defined_ref(text)
        if parsed is None or parsed[0] not in sheets:
            found.setdefault((name, scope), text)
    return [(n, "=" + _strip_xl_prefixes(t), sc) for (n, sc), t in found.items()]


def _xlsx_defined_names_xml(names: list[NamedRange], sheet_names: list[str]) -> str:
    """The ``<definedNames>`` element for ``names``, or "" when there are none.

    A sheet-less name resolves on the formula's own sheet. xlsx expresses that
    as one sheet-local name per sheet, each pointing at its own sheet.
    """
    from xml.sax.saxutils import escape, quoteattr

    els: list[str] = []
    for nr in names:
        own = f' localSheetId="{sheet_names.index(nr.scope)}"' if nr.scope in sheet_names else ""
        if nr.scope is not None and not own:
            continue  # its sheet is gone
        if nr.formula is not None:
            text = escape(_add_xl_prefixes(nr.formula.removeprefix("=")))
            els.append(f"<definedName name={quoteattr(nr.name)}{own}>{text}</definedName>")
            continue
        rng = f"${col_name(nr.c1)}${nr.r1 + 1}"
        if (nr.c1, nr.r1) != (nr.c2, nr.r2):
            rng += f":${col_name(nr.c2)}${nr.r2 + 1}"
        if nr.sheet is None and nr.scope is None:
            targets: list[tuple[int | None, str]] = list(enumerate(sheet_names))
        elif (nr.sheet or nr.scope) in sheet_names:
            lid = sheet_names.index(nr.scope) if nr.scope else None
            targets = [(lid, nr.sheet or nr.scope)]  # type: ignore[list-item]
        else:
            continue  # its sheet is gone; the name already resolves to nothing
        for lid, sheet in targets:
            scope = "" if lid is None else f' localSheetId="{lid}"'
            ref_text = "'" + sheet.replace("'", "''") + "'!" + rng
            els.append(
                f"<definedName name={quoteattr(nr.name)}{scope}>{escape(ref_text)}</definedName>"
            )
    return f"<definedNames>{''.join(els)}</definedNames>" if els else ""


# xlsx column widths are in characters of the default font's widest digit, plus
# 5 pixels of padding. 7 pixels is that digit in Calibri 11 at 96 dpi; the true
# size depends on the reader's font, so pixel widths convert approximately.
_XLSX_DIGIT_PX = 7
_XLSX_PAD_PX = 5
_XLSX_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_XLSX_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _xlsx_sheet_parts(z: Any, root: Any) -> dict[str, str]:
    """Map each sheet name to its worksheet part path in the open zip ``z``."""
    import xml.etree.ElementTree as ET

    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))  # noqa: S314
    targets = {
        rel.get("Id"): rel.get("Target", "")
        for rel in rels.findall(f"{_XLSX_PKG_REL_NS}Relationship")
    }
    parts: dict[str, str] = {}
    sheets = root.find(f"{_XLSX_NS}sheets")
    for el in [] if sheets is None else sheets.findall(f"{_XLSX_NS}sheet"):
        target = targets.get(el.get(f"{_XLSX_REL_NS}id"), "")
        if target:
            parts[el.get("name", "")] = target[1:] if target.startswith("/") else "xl/" + target
    return parts


_XLSX_TABLE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/table"
_XLSX_TABLE_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml"


def _xml_attr(text: str) -> str:
    from xml.sax.saxutils import escape

    return escape(text, {'"': "&quot;", "\n": "&#10;", "\r": "&#13;", "\t": "&#9;"})


def _xlsx_table_xml(t: Table, tid: int, names: list[str]) -> bytes:
    """Table part for ``t`` with column ``names``. A part read
    from a file is patched in place, keeping its filters and sort state;
    otherwise, or once its shape has changed, a minimal part is written."""
    from .xlsx_styles import without_dxfs

    ref = f"{cellname(t.c1, t.r1)}:{cellname(t.c2, t.r2)}"
    d1, d2 = t.data_rows()
    filt = f"{cellname(t.c1, t.r1)}:{cellname(t.c2, d2)}"
    xml = t.xml
    if xml is not None:
        cols = re.findall(r"<tableColumn\b", xml)
        no_header = bool(re.search(r'<table\b[^>]*\sheaderRowCount="0"', xml))
        has_totals = bool(re.search(r'<table\b[^>]*\stotalsRowCount="[1-9]', xml))
        if len(cols) != len(names) or no_header == bool(t.header) or has_totals != bool(t.totals):
            xml = None
    if xml is not None:
        xml = re.sub(r'(<table\b[^>]*?\sref=")[^"]*', lambda m: m.group(1) + ref, xml, count=1)
        xml = re.sub(r'(<table\b[^>]*?\sid=")\d+', lambda m: m.group(1) + str(tid), xml, count=1)
        xml = re.sub(r'(<autoFilter\b[^>]*?\sref=")[^"]*', lambda m: m.group(1) + filt, xml)
        data = f"{cellname(t.c1, d1)}:{cellname(t.c2, d2)}"
        xml = re.sub(r'(<sortState\b[^>]*?\sref=")[^"]*', lambda m: m.group(1) + data, xml)
        it = iter(names)
        xml = re.sub(
            r'(<tableColumn\b[^>]*?\sname=")([^"]*)',
            lambda m: m.group(1) + _xml_attr(next(it)),
            xml,
        )
        return without_dxfs(xml).encode("utf-8")
    name = _xml_attr(t.name)
    flags = ("" if t.header else ' headerRowCount="0"') + (
        ' totalsRowCount="1"' if t.totals else ' totalsRowShown="0"'
    )
    columns = "".join(
        f'<tableColumn id="{i + 1}" name="{_xml_attr(n)}"/>' for i, n in enumerate(names)
    )
    style = _xml_attr(t.style or "TableStyleMedium2")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<table xmlns="{_XLSX_NS[1:-1]}" id="{tid}" name="{name}" displayName="{name}"'
        f' ref="{ref}"{flags}>'
        + (f'<autoFilter ref="{filt}"/>' if t.header else "")
        + f'<tableColumns count="{len(names)}">{columns}</tableColumns>'
        f'<tableStyleInfo name="{style}" showFirstColumn="0" showLastColumn="0"'
        ' showRowStripes="1" showColumnStripes="0"/></table>'
    ).encode("utf-8")


_XLSX_ABSPATH_RE = re.compile(
    rb"<mc:AlternateContent\b(?:(?!</mc:AlternateContent>).)*?absPath.*?</mc:AlternateContent>",
    re.DOTALL,
)
_XLSX_LINK_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink"
_XLSX_LINK_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.externalLink+xml"


def _xlsx_links_patch(
    members: list[tuple[Any, bytes]], links: list[_LinkPart]
) -> tuple[list[tuple[Any, bytes]], bytes]:
    """``members`` with the externalLink parts ``links`` added, numbered in
    order so `[N]` still names the same link, and the workbook's
    `<externalReferences>` element for them."""
    import zipfile

    out = list(members)
    by_name = {info.filename: i for i, (info, _) in enumerate(out)}
    rels_at, types_at = by_name["xl/_rels/workbook.xml.rels"], by_name["[Content_Types].xml"]
    rels, types = out[rels_at][1], out[types_at][1]
    rid = max((int(m) for m in re.findall(rb'Id="rId(\d+)"', rels)), default=0)
    refs = b""
    for n, (xml, part_rels) in enumerate(links, 1):
        rid += 1
        target = f"externalLinks/externalLink{n}.xml"
        out.append((zipfile.ZipInfo(f"xl/{target}"), xml))
        if part_rels is not None:
            rels_path = f"xl/externalLinks/_rels/externalLink{n}.xml.rels"
            out.append((zipfile.ZipInfo(rels_path), part_rels))
        rel = f'<Relationship Id="rId{rid}" Type="{_XLSX_LINK_REL}" Target="{target}"/>'
        rels = _insert_once(rels, b"</Relationships>", rel.encode())
        override = f'<Override PartName="/xl/{target}" ContentType="{_XLSX_LINK_TYPE}"/>'
        types = _insert_once(types, b"</Types>", override.encode())
        refs += f'<externalReference r:id="rId{rid}"/>'.encode()
    out[rels_at] = (out[rels_at][0], rels)
    out[types_at] = (out[types_at][0], types)
    return out, b"<externalReferences>" + refs + b"</externalReferences>"


def _xlsx_tables_patch(
    members: list[tuple[Any, bytes]], parts: dict[str, str], tables: dict[str, list[bytes]]
) -> list[tuple[Any, bytes]]:
    """``members`` with the table parts ``tables`` (sheet -> part XML) added:
    the parts, each sheet's relationships and `tableParts`, and content types."""
    import posixpath
    import zipfile

    by_name = {info.filename: i for i, (info, _) in enumerate(members)}
    out = list(members)
    overrides = b""
    n = 0
    for part, sheet in parts.items():
        xmls = tables.get(sheet)
        if not xmls:
            continue
        head, tail = posixpath.split(part)
        rels_path = f"{head}/_rels/{tail}.rels"
        if rels_path in by_name:
            rels = out[by_name[rels_path]][1]
        else:
            rels = (
                b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                b"</Relationships>"
            )
        rid = max((int(m) for m in re.findall(rb'Id="rId(\d+)"', rels)), default=0)
        refs = b""
        for xml in xmls:
            n += 1
            rid += 1
            target = f"xl/tables/table{n}.xml"
            out.append((zipfile.ZipInfo(target), xml))
            rel = (
                f'<Relationship Id="rId{rid}" Type="{_XLSX_TABLE_REL}"'
                f' Target="../tables/table{n}.xml"/>'
            ).encode()
            rels = _insert_once(rels, b"</Relationships>", rel)
            refs += f'<tablePart r:id="rId{rid}"/>'.encode()
            overrides += (
                f'<Override PartName="/{target}" ContentType="{_XLSX_TABLE_TYPE}"/>'
            ).encode()
        if rels_path in by_name:
            out[by_name[rels_path]] = (out[by_name[rels_path]][0], rels)
        else:
            out.append((zipfile.ZipInfo(rels_path), rels))
        i = by_name[part]
        rel_ns = _XLSX_REL_NS[1:-1].encode()
        block = (
            b'<tableParts xmlns:r="'
            + rel_ns
            + b'" count="'
            + str(len(xmls)).encode()
            + b'">'
            + refs
            + b"</tableParts>"
        )
        if b"<extLst" in out[i][1]:
            raise ValueError("unexpected worksheet layout; tables not written")
        out[i] = (out[i][0], _insert_once(out[i][1], b"</worksheet>", block))
    if overrides:
        i = by_name["[Content_Types].xml"]
        out[i] = (out[i][0], _insert_once(out[i][1], b"</Types>", overrides))
    return out


def _xlsx_part_rels(z: Any, part: str) -> dict[str, tuple[str, str]]:
    """Relationship id -> (type, part path) for ``part`` in the open zip ``z``."""
    import posixpath
    import xml.etree.ElementTree as ET

    head, tail = posixpath.split(part)
    try:
        rels = ET.fromstring(z.read(f"{head}/_rels/{tail}.rels"))  # noqa: S314
    except KeyError:
        return {}
    out = {}
    for rel in rels.findall(f"{_XLSX_PKG_REL_NS}Relationship"):
        target = rel.get("Target", "")
        path = target[1:] if target.startswith("/") else posixpath.normpath(f"{head}/{target}")
        out[rel.get("Id", "")] = (rel.get("Type", ""), path)
    return out


def _xlsx_read_tables(filename: str, root: Any) -> list[Table]:
    """The tables of every worksheet in ``filename``. Never raises: a table
    that cannot be read is left out, and its references give #REF!."""
    import xml.etree.ElementTree as ET
    import zipfile

    tables: list[Table] = []
    if root is None:
        return tables
    try:
        with zipfile.ZipFile(filename) as z:
            for sheet, part in _xlsx_sheet_parts(z, root).items():
                for kind, path in _xlsx_part_rels(z, part).values():
                    if kind != _XLSX_TABLE_REL:
                        continue
                    try:
                        raw = z.read(path)
                        el = ET.fromstring(raw)  # noqa: S314 -- see _xlsx_workbook_xml
                    except (KeyError, ET.ParseError):
                        continue
                    span = _parse_defined_ref("T!" + el.get("ref", ""))
                    name = el.get("displayName") or el.get("name")
                    if span is None or not name:
                        continue
                    _, c1, r1, c2, r2 = span
                    cols = [tc.get("name", "") for tc in el.iter(f"{_XLSX_NS}tableColumn")]
                    if len(cols) != c2 - c1 + 1:
                        continue
                    header = 0 if el.get("headerRowCount") == "0" else 1
                    totals = 1 if el.get("totalsRowCount", "0") not in ("", "0") else 0
                    info = el.find(f"{_XLSX_NS}tableStyleInfo")
                    style = info.get("name") if info is not None else None
                    tables.append(
                        Table(
                            name,
                            sheet,
                            c1,
                            r1,
                            c2,
                            r2,
                            cols,
                            header,
                            totals,
                            raw.decode("utf-8"),
                            style,
                        )
                    )
    except (OSError, ValueError, zipfile.BadZipFile):
        return []
    return tables


def _xlsx_freeze_patch(data: bytes, tc: int, tr: int) -> bytes:
    """Freeze the first ``tc`` columns and ``tr`` rows of one worksheet part."""
    if not (tc or tr):
        return data
    m = re.search(rb"<sheetView\b[^>]*?(/?)>", data)
    if m is None or data.count(b"<sheetView ") != 1:
        raise ValueError("unexpected worksheet layout; frozen panes not written")
    active = "bottomRight" if tc and tr else "topRight" if tc else "bottomLeft"
    pane = (
        (f'<pane xSplit="{tc}"' if tc else "<pane")
        + (f' ySplit="{tr}"' if tr else "")
        + f' topLeftCell="{cellname(tc, tr)}" activePane="{active}" state="frozen"/>'
    ).encode()
    head = m.group(0)
    # `<sheetView .../>` opens up to hold the pane.
    new = head[:-2] + b">" + pane + b"</sheetView>" if m.group(1) else head + pane
    return data[: m.start()] + new + data[m.end() :]


def _xlsx_widths_patch(data: bytes, cw: int, widths: dict[int, int]) -> bytes:
    """Add ``defaultColWidth`` and a ``<cols>`` element to one worksheet part."""
    marker = b"<sheetFormatPr "
    if data.count(marker) != 1 or data.count(b"<sheetData") != 1 or b"<cols" in data:
        raise ValueError("unexpected worksheet layout; column widths not written")
    data = data.replace(marker, marker + f'defaultColWidth="{cw}" '.encode())
    if widths:
        cols = "".join(
            f'<col min="{c + 1}" max="{c + 1}" '
            f'width="{round((w - _XLSX_PAD_PX) / _XLSX_DIGIT_PX, 2)}" customWidth="1"/>'
            for c, w in sorted(widths.items())
        )
        data = data.replace(b"<sheetData", f"<cols>{cols}</cols>".encode() + b"<sheetData")
    return data


def _xlsx_postprocess(
    path: str,
    names_xml: str,
    cw: int,
    widths: dict[str, dict[int, int]],
    arrays: dict[str, list[tuple[str, str, bool]]],
    errors: dict[str, list[tuple[str, str]]],
    xstyles: dict[str, dict[tuple[int, int], XStyle]] | None = None,
    font: tuple[str, float] | None = None,
    layout: dict[str, tuple[list[tuple[int, int, int, int]], dict[int, float]]] | None = None,
    tables: dict[str, list[bytes]] | None = None,
    freeze: dict[str, tuple[int, int]] | None = None,
    iterate: tuple[int, float] | None = None,
    hidden: dict[str, tuple[set[int], str | None]] | None = None,
    links: list[_LinkPart] | None = None,
    model_doc: dict[str, Any] | None = None,
    origin: tuple[str, str] = ("", ""),
) -> None:
    """Add defined names, column widths, dynamic arrays, `XStyle`s, the
    iteration setting and links to other workbooks to the xlsx at ``path``.

    OpenXLSX has no API for a defined name, a sheet's default column width or
    an array formula. The schema places ``definedNames`` directly after
    ``sheets``, and ``cols`` directly before ``sheetData``. ``arrays`` maps a
    sheet to ``(cell, span)`` for each formula to mark as a dynamic array, and
    ``errors`` to ``(cell, code)`` for each error constant.
    Raises when a part does not have the layout OpenXLSX writes, rather than
    guess.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    from . import xlsx_styles

    with zipfile.ZipFile(path) as z:
        members = [(info, z.read(info)) for info in z.infolist()]
        root = ET.fromstring(z.read("xl/workbook.xml"))  # noqa: S314
        parts = {part: name for name, part in _xlsx_sheet_parts(z, root).items()}
    # `XStyle`s: one new cell format per (format OpenXLSX gave the cell, style).
    xstyles = {k: v for k, v in (xstyles or {}).items() if v}
    xf_new: dict[tuple[int, XStyle], int] = {}
    if font:
        members = [
            (info, xlsx_styles.set_default_font(data, *font))
            if info.filename == "xl/styles.xml"
            else (info, data)
            for info, data in members
        ]
    if xstyles:
        data_of = {info.filename: data for info, data in members}
        wanted: set[tuple[int, XStyle]] = set()
        for part, sheet in parts.items():
            styled = xstyles.get(sheet)
            if styled:
                old = xlsx_styles.read_cell_xfs(data_of[part])
                wanted |= {(old.get(pos, 0), st) for pos, st in styled.items()}
        new_styles, xf_new = xlsx_styles.patch_styles(data_of["xl/styles.xml"], wanted)
        members = [
            (info, new_styles if info.filename == "xl/styles.xml" else data)
            for info, data in members
        ]
    if tables:
        members = _xlsx_tables_patch(members, parts, tables)
    ext_refs = b""
    if model_doc:
        from . import xlsxmodel

        members = xlsxmodel.add_part(members, model_doc)
    if links:
        members, ext_refs = _xlsx_links_patch(members, links)
    marker = b"</sheets>"
    with zipfile.ZipFile(path, "w") as z:
        for info, data in members:
            if info.filename == "xl/workbook.xml":
                # OpenXLSX's template names its author's folder in `absPath`, and
                # Excel resolves a relative link against it.
                data = _XLSX_ABSPATH_RE.sub(b"", data, count=1)
                if names_xml or ext_refs:
                    if data.count(marker) != 1 or re.search(
                        rb"<definedNames|<externalReferences", data
                    ):
                        raise ValueError("unexpected xl/workbook.xml layout; names not written")
                    # The schema orders `externalReferences` before `definedNames`.
                    data = data.replace(marker, marker + ext_refs + names_xml.encode("utf-8"))
                if iterate:
                    data = _xlsx_iterate_patch(data, iterate)
            elif info.filename in parts:
                sheet = parts[info.filename]
                data = _xlsx_widths_patch(data, cw, widths.get(sheet, {}))
                data = _xlsx_freeze_patch(data, *(freeze or {}).get(sheet, (0, 0)))
                data = _xlsx_arrays_patch(data, arrays.get(sheet, []))
                data = _xlsx_errors_patch(data, errors.get(sheet, []))
                if xstyles.get(sheet):
                    data = xlsx_styles.patch_sheet(
                        data, xstyles[sheet], lambda old, st: xf_new[(old, st)]
                    )
                merges, heights = (layout or {}).get(sheet, ([], {}))
                if merges or heights:
                    data = xlsx_styles.patch_layout(data, merges, heights)
                rows, autofilter = (hidden or {}).get(sheet, (set(), None))
                if rows or autofilter:
                    data = xlsx_styles.patch_hidden(data, rows, autofilter)
            elif info.filename == "docProps/core.xml":  # the template names its own author
                data = _xlsx_core_xml(*origin)
            elif info.filename == "docProps/app.xml":
                # OpenXLSX's template claims to be Excel; `--check` needs the truth.
                data = _XLSX_APP_RE.sub(b"<Application>gridcalc</Application>", data, count=1)
            elif arrays and info.filename == "[Content_Types].xml":
                data = _insert_once(data, b"</Types>", _XLSX_METADATA_TYPE)
            elif arrays and info.filename == "xl/_rels/workbook.xml.rels":
                n = max((int(m) for m in re.findall(rb'Id="rId(\d+)"', data)), default=0) + 1
                rel = _XLSX_METADATA_REL.replace(b"{id}", str(n).encode())
                data = _insert_once(data, b"</Relationships>", rel)
            z.writestr(info, data)
        if arrays:
            z.writestr("xl/metadata.xml", _XLSX_METADATA)


# The cell metadata that marks a formula as a dynamic array (`cm="1"`), as
# Excel and XlsxWriter write it.
_XLSX_METADATA = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    b'<metadata xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    b' xmlns:xda="http://schemas.microsoft.com/office/spreadsheetml/2017/dynamicarray">'
    b'<metadataTypes count="1"><metadataType name="XLDAPR" minSupportedVersion="120000"'
    b' copy="1" pasteAll="1" pasteValues="1" merge="1" splitFirst="1" rowColShift="1"'
    b' clearFormats="1" clearComments="1" assign="1" coerce="1" cellMeta="1"/>'
    b'</metadataTypes><futureMetadata name="XLDAPR" count="1"><bk><extLst>'
    b'<ext uri="{bdbb8cdc-fa1e-496e-a857-3c3f30c029c3}">'
    b'<xda:dynamicArrayProperties fDynamic="1" fCollapsed="0"/></ext></extLst></bk>'
    b'</futureMetadata><cellMetadata count="1"><bk><rc t="1" v="0"/></bk></cellMetadata>'
    b"</metadata>"
)
_XLSX_METADATA_TYPE = (
    b'<Override PartName="/xl/metadata.xml" ContentType='
    b'"application/vnd.openxmlformats-officedocument.spreadsheetml.sheetMetadata+xml"/>'
)
_XLSX_METADATA_REL = (
    b'<Relationship Id="rId{id}" Type='
    b'"http://schemas.openxmlformats.org/officeDocument/2006/relationships/sheetMetadata"'
    b' Target="metadata.xml"/>'
)


def _insert_once(data: bytes, marker: bytes, new: bytes) -> bytes:
    """``data`` with ``new`` before its one ``marker``."""
    if data.count(marker) != 1:
        raise ValueError(f"unexpected xlsx layout at {marker!r}; not written")
    return data.replace(marker, new + marker)


def _xlsx_errors_patch(data: bytes, cells: list[tuple[str, str]]) -> bytes:
    """Turn each ``(cell, code)`` formula in one worksheet part into an error value."""
    for cell, code in cells:
        head = b'<c r="' + cell.encode() + b'"'
        new = head + rb'\1 t="e"><v>' + code.encode() + b"</v></c>"
        pat = re.escape(head) + rb'((?: [\w:]+="[^"]*")*)><f>[^<]*</f>(?:<v>[^<]*</v>)?</c>'
        data, n = re.subn(pat, new, data)
        if n != 1:
            raise ValueError(f"unexpected worksheet layout at {cell}; error value not written")
    return data


def _xlsx_arrays_patch(data: bytes, cells: list[tuple[str, str, bool]]) -> bytes:
    """Mark each ``(cell, span, dynamic)`` formula in one worksheet part as an
    array formula; a dynamic one also carries the dynamic-array flag."""
    for cell, span, dynamic in cells:
        head = b'<c r="' + cell.encode() + b'"'
        cm = b' cm="1"' if dynamic else b""
        new = head + rb"\1" + cm + b'><f t="array" ref="' + span.encode() + b'">'
        data, n = re.subn(re.escape(head) + rb'((?: [\w:]+="[^"]*")*)><f>', new, data)
        if n != 1:
            raise ValueError(f"unexpected worksheet layout at {cell}; array formula not written")
    return data


def _xlsx_read_widths(
    filename: str, root: Any
) -> dict[str, tuple[float | None, dict[int, int], tuple[int, int]]]:
    """Each sheet's ``(defaultColWidth, {col: pixels}, (frozen columns, rows))``.
    Never raises.

    Reads each worksheet only up to ``sheetData``, which follows the widths.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    out: dict[str, tuple[float | None, dict[int, int], tuple[int, int]]] = {}
    if root is None:
        return out
    try:
        with zipfile.ZipFile(filename) as z:
            for name, part in _xlsx_sheet_parts(z, root).items():
                default: float | None = None
                cols: dict[int, int] = {}
                freeze = (0, 0)
                with z.open(part) as f:
                    for _, el in ET.iterparse(f, events=("start",)):  # noqa: S314
                        if el.tag == f"{_XLSX_NS}sheetData":
                            break
                        if el.tag == f"{_XLSX_NS}sheetFormatPr":
                            with contextlib.suppress(ValueError):
                                default = float(el.get("defaultColWidth", ""))
                        elif el.tag == f"{_XLSX_NS}pane" and el.get("state") in (
                            "frozen",
                            "frozenSplit",
                        ):
                            with contextlib.suppress(ValueError):
                                # A split may be fractional in a file; a freeze is whole lines.
                                xs = int(float(el.get("xSplit", "0")))
                                ys = int(float(el.get("ySplit", "0")))
                                freeze = (min(max(xs, 0), NCOL - 1), min(max(ys, 0), NROW - 1))
                        elif el.tag == f"{_XLSX_NS}col":
                            try:
                                lo, hi = int(el.get("min", "")), int(el.get("max", ""))
                                px = round(
                                    float(el.get("width", "")) * _XLSX_DIGIT_PX + _XLSX_PAD_PX
                                )
                            except ValueError:
                                continue
                            if COL_PX_MIN <= px <= COL_PX_MAX:
                                for c in range(max(lo, 1) - 1, min(hi, NCOL)):
                                    cols[c] = px
                out[name] = (default, cols, freeze)
    except (KeyError, zipfile.BadZipFile, OSError, ET.ParseError):
        return {}
    return out


# Characters outside the XML 1.0 `Char` production. One makes the part unreadable.
_XML_INVALID = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _sheet_name_error(name: str) -> str | None:
    """Why Excel would reject ``name`` as a sheet name, or None."""
    if _XML_INVALID.search(name):
        return f"sheet name {name!r} has a control character, which xlsx cannot hold"
    if not name.strip() or len(name) > 31:
        return f"sheet name {name!r} must be 1-31 characters for xlsx"
    if any(ch in name for ch in ":\\/?*[]") or name[0] == "'" or name[-1] == "'":
        return f"sheet name {name!r} has a character xlsx forbids (: \\ / ? * [ ] or edge ')"
    if name.lower() == "history":
        return "sheet name 'History' is reserved in xlsx"
    return None


def _xlsx_sheet_name_error(names: list[str]) -> str | None:
    """Why Excel would reject this list of sheet names, or None."""
    seen: set[str] = set()
    for name in names:
        err = _sheet_name_error(name)
        if err:
            return err
        if name.lower() in seen:
            return f"sheet name {name!r} differs from another only by case, which xlsx forbids"
        seen.add(name.lower())
    return None


# `fmt` letters with an xlsx number format. `I` truncates and xlsx `0` rounds,
# so a fractional value displays one higher in Excel.
_XLSX_LETTER_CODES = {"$": "0.00", "%": "0.00%", "I": "0"}
# Built-in numeric numFmtIds, which carry no code in the file.
_XLSX_BUILTIN_NUMBER_CODES = {
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    12: "# ?/?",
    13: "# ??/??",
    37: "#,##0 ;(#,##0)",
    38: "#,##0 ;[Red](#,##0)",
    39: "#,##0.00;(#,##0.00)",
    40: "#,##0.00;[Red](#,##0.00)",
    48: "##0.0E+0",
}
_XLSX_NUMBER_CODE_RE = re.compile(r"(#,##0|0)(?:\.(0+))?(%|E\+0+)?")


# The most decimal places Excel's number formats show.
MAX_DECIMALS = 30


def _xlsx_code_for_spec(spec: str) -> str:
    """The xlsx number-format code for a ``fmt_float`` spec, or "" for none."""
    m = re.fullmatch(r"(,?)(?:\.(\d+))?([fe%]?)", spec)
    if not spec or m is None:
        return ""
    commas, prec, kind = m.group(1), m.group(2), m.group(3) or "f"
    n = int(prec) if prec is not None else (0 if commas else 6)
    if n > MAX_DECIMALS:
        return ""
    code = ("#,##0" if commas and kind != "e" else "0") + ("." + "0" * n if n else "")
    return code + {"e": "E+00", "%": "%"}.get(kind, "")


def _spec_for_xlsx_code(code: str, fmt_id: int) -> str:
    """The ``fmt_float`` spec for a plain xlsx number format, or "" for none."""
    code = code or _XLSX_BUILTIN_NUMBER_CODES.get(fmt_id, "")
    m = _XLSX_NUMBER_CODE_RE.fullmatch(code.split(";")[0].strip())
    if m is None:
        return ""
    kind = "f" if not m.group(3) else "%" if m.group(3) == "%" else "e"
    commas = "," if m.group(1) == "#,##0" and kind != "e" else ""
    return f"{commas}.{len(m.group(2) or '')}{kind}"


def _fmtstr_for_xlsx_code(code: str, fmt_id: int) -> str:
    """What `Cell.fmtstr` keeps for an xlsx number format: a ``fmt_float``
    spec when one says the same, else the code itself; "" for General."""
    code = code or _XLSX_BUILTIN_NUMBER_CODES.get(fmt_id, "")
    if not code or code.strip().lower() == "general":
        return ""
    one_section = ";" not in code
    return (_spec_for_xlsx_code(code, 0) if one_section else "") or code


def _xlsx_cell_style(cl: Cell, global_fmt: str) -> tuple[str, int]:
    """A cell's xlsx number-format code and style bits, matching `fmtcell`.

    Bits: 1 bold, 2 italic, 4 underline, 8 left-aligned, 16 right-aligned.
    """
    bits = (1 if cl.bold else 0) | (2 if cl.italic else 0) | (4 if cl.underline else 0)
    code = ""
    if cl.fmtstr:
        from .display import fmt_float

        if is_date_format(cl.fmtstr) or fmt_float(0.0, cl.fmtstr) is None:
            code = cl.fmtstr  # an xlsx code already
        else:
            code = _xlsx_code_for_spec(cl.fmtstr)
    # The format belongs to the cell, whatever it holds now: a formula showing
    # text today may show a number tomorrow.
    if cl.type == LABEL:
        return code, bits  # labels are always left-aligned
    fc = cl.fmt if cl.fmt not in ("", "D") else global_fmt
    if cl.sval is not None:
        # A text result is right-aligned unless `L`; xlsx left-aligns text.
        return code, bits | (8 if fc == "L" else 16)
    if code:
        return code, bits  # `fmtcell` right-aligns a `fmtstr` number whatever the letter says
    return _XLSX_LETTER_CODES.get(fc, ""), bits | {"L": 8, "R": 16}.get(fc, 0)


def _xlsx_write_cells(
    filename: str, cells: list[tuple[Any, ...]], sheet_names: list[str] | None = None
) -> None:
    """Write ``(sheet_name, col0, row0, kind, value[, cached][, numfmt][, style])`` tuples.

    ``kind`` is in ``{'s','n','b','f'}``. For ``'f'``, ``value`` is the
    formula text (with or without leading ``=``) and the optional 6th
    element is a cached number or bool (``None`` writes no cached value).
    ``numfmt`` is a number-format code and ``style`` the bits from
    ``_xlsx_cell_style``.
    ``sheet_names`` lists every sheet in workbook order and fixes both the
    sheet order and the fate of sheets holding no cells; without it, sheets
    are created in the order they first appear in ``cells``. Raises on
    failure.
    """
    from gridcalc import _core

    _core.xlsx_write(filename, cells, list(sheet_names or []))


def _bare_struct_refs(node: Any) -> Iterator[Any]:
    """The structured references in ``node`` that name no table: `[Qty]`."""
    import dataclasses

    from .formula.ast_nodes import StructRef as F_StructRef

    stack = [node]
    while stack:
        n = stack.pop()
        if type(n) is F_StructRef:
            if n.table is None:
                yield n
        elif isinstance(n, tuple):
            stack.extend(n)
        elif dataclasses.is_dataclass(n) and not isinstance(n, type):
            stack.extend(getattr(n, f.name) for f in dataclasses.fields(n))


def _ast_has_pycall(node: Any) -> bool:
    from .formula.ast_nodes import (
        Apply,
        BinOp,
        Call,
        Percent,
        PyCall,
        UnaryOp,
    )

    if isinstance(node, PyCall):
        return True
    if isinstance(node, Call):
        return any(_ast_has_pycall(a) for a in node.args)
    if isinstance(node, Apply):
        return _ast_has_pycall(node.func) or any(_ast_has_pycall(a) for a in node.args)
    if isinstance(node, BinOp):
        while isinstance(node, BinOp):  # a long chain nests on the left; loop it
            if _ast_has_pycall(node.right):
                return True
            node = node.left
        return _ast_has_pycall(node)
    if isinstance(node, (UnaryOp, Percent)):
        return _ast_has_pycall(node.operand)
    return False


# Shared sentinel for read access to unpopulated cells.
# Must never be mutated -- all mutation paths go through cells
# that already exist in the sparse dict (post-setcell).
class _FrozenCell(Cell):
    """The shared placeholder returned for cells that don't exist yet.

    ``_ColProxy`` hands the *same* object back for every empty coordinate, so
    a caller that writes through ``grid.cells[c][r]`` without checking whether
    the cell exists mutates a process-wide singleton: every empty cell in
    every Grid then reports the written value. That failure is silent, global,
    and survives into unrelated Grids.

    Writing is therefore refused outright. Callers that intend to create a
    cell must go through ``Grid._ensure_cell`` (or ``setcell``), which stores
    a real Cell in the sparse dict.
    """

    __slots__ = ()

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(
            f"cannot assign to {name!r} on the shared empty-cell placeholder; "
            "use Grid._ensure_cell(c, r) to create a real cell first"
        )


def _make_empty_cell() -> Cell:
    """Build the singleton as a normal Cell, then freeze it.

    Re-classing after construction is what lets ``Cell.__init__`` populate the
    slots through ordinary assignment; ``_FrozenCell`` adds no slots of its
    own, so the layouts are compatible.
    """
    cl = Cell()
    cl.__class__ = _FrozenCell
    return cl


_EMPTY_CELL = _make_empty_cell()


class _ColProxy:
    """Emulates cells[c][r] access against the sparse dict."""

    __slots__ = ("_cells", "_c")

    def __init__(self, cells: dict[tuple[int, int], Cell], c: int) -> None:
        self._cells = cells
        self._c = c

    def __getitem__(self, r: int) -> Cell:
        return self._cells.get((self._c, r), _EMPTY_CELL)

    def __setitem__(self, r: int, value: Cell) -> None:
        self._cells[(self._c, r)] = value


class _CellsProxy:
    """Emulates the old cells[c][r] 2D-array interface over a sparse dict."""

    __slots__ = ("_cells",)

    def __init__(self, cells: dict[tuple[int, int], Cell]) -> None:
        self._cells = cells

    def __getitem__(self, c: int) -> _ColProxy:
        return _ColProxy(self._cells, c)


def _quote_sheet(name: str) -> str:
    """``name`` as a formula sheet qualifier: bare when it lexes as one
    identifier, else in single quotes with ``'`` doubled."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and name.upper() not in ("TRUE", "FALSE"):
        return name
    return "'" + name.replace("'", "''") + "'"


def _rewrite_sheet_prefix(text: str, old: str, new: str) -> str:
    """Replace ``<old>!`` sheet prefixes in formula ``text`` with ``<new>!``.

    Matches bare and quoted (``'My Data'!``) qualifiers, and quotes ``new``
    when it needs quoting. Skips double-quoted string literals (``""`` is
    the escape for a literal quote). A qualifier must start on a
    non-identifier boundary, so ``X<old>!`` does not match.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            # Pass through the entire quoted string verbatim.
            out.append(ch)
            i += 1
            while i < n:
                if text[i] == '"':
                    out.append('"')
                    i += 1
                    if i < n and text[i] == '"':
                        # Escaped quote inside the string.
                        out.append('"')
                        i += 1
                        continue
                    break
                out.append(text[i])
                i += 1
            continue
        prev = text[i - 1] if i > 0 else ""
        sp = None if prev.isalnum() or prev == "_" else _span_at(text, i)
        if sp:
            out.append(sp.group(0))  # `rename_sheet` rewrites 3D qualifiers itself
            i = sp.end()
            continue
        q = None if prev.isalnum() or prev == "_" else _SHEET_QUAL_RE.match(text, i)
        if q:
            quoted, bare = q.group(1), q.group(2)
            sheet = bare if quoted is None else quoted.replace("''", "'")
            same = sheet.casefold() == old.casefold()
            out.append(_quote_sheet(new) + "!" if same else q.group(0))
            i = q.end()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _decode_widths(payload: Any) -> dict[int, int]:
    """Parse a sheet's ``widths`` mapping from JSON, dropping anything odd.

    Keys arrive as strings (JSON object keys always do) and both keys and
    values come from a file the loader does not control, so entries that are
    not in-range integers are skipped rather than trusted -- a malformed
    width should cost the user that one column's size, not the workbook.
    """
    if not isinstance(payload, dict):
        return {}
    out: dict[int, int] = {}
    for key, value in payload.items():
        try:
            col, width = int(key), int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= col < NCOL and COL_PX_MIN <= width <= COL_PX_MAX:
            out[col] = width
    return out


_TABLE_NAME_RE = re.compile(r"[A-Za-z_\\][A-Za-z0-9_.]{0,254}")
_TABLE_STYLE_RE = re.compile(r"[A-Za-z0-9 _-]{1,64}")


def _json_tables(raw: Any, sheets: set[str]) -> list[Table]:
    """Tables from a JSON file, which is untrusted: an entry that is not a
    well-formed table on an existing sheet is dropped."""
    out: list[Table] = []
    seen: set[str] = set()
    for t in raw if isinstance(raw, list) else []:
        if not isinstance(t, dict):
            continue
        name, sheet, rng, cols = t.get("name"), t.get("sheet"), t.get("ref"), t.get("columns")
        header, totals, style = t.get("header", 1), t.get("totals", 0), t.get("style")
        if not (
            isinstance(name, str)
            and _TABLE_NAME_RE.fullmatch(name)
            and name.casefold() not in seen
            and sheet in sheets
            and isinstance(rng, str)
            and isinstance(cols, list)
            and all(isinstance(c, str) and 0 < len(c) <= 255 for c in cols)
            and len({c.casefold() for c in cols}) == len(cols)
            and header in (0, 1)
            and totals in (0, 1)
            and (style is None or (isinstance(style, str) and _TABLE_STYLE_RE.fullmatch(style)))
        ):
            continue
        span = _parse_defined_ref("T!" + rng)
        if span is None:
            continue
        _, c1, r1, c2, r2 = span
        if len(cols) != c2 - c1 + 1 or r2 - r1 + 1 <= header + totals:
            continue
        seen.add(name.casefold())
        out.append(Table(name, sheet, c1, r1, c2, r2, list(cols), header, totals, None, style))
    return out


def _json_cached(v: Any) -> Any:
    """A saved external-link value from JSON: a number, text, logical or error code."""
    from .formula.errors import parse_error_literal

    if isinstance(v, bool) or (isinstance(v, (int, float)) and math.isfinite(v)):
        return float(v) if not isinstance(v, bool) else v
    if isinstance(v, str):
        err = parse_error_literal(v)
        return err if err is not None else v[:32767]
    return None


_LINK_SHEET_RE = re.compile(r"\[\d+\].+")


def _json_links(v: Any) -> dict[str, dict[tuple[int, int], Any]]:
    """Cached link sheets from JSON, ``{"[1]Data": {"A1": value}}``, less malformed entries."""
    out: dict[str, dict[tuple[int, int], Any]] = {}
    if not isinstance(v, dict):
        return out
    for name, cells in v.items():
        if not (
            isinstance(name, str) and _LINK_SHEET_RE.fullmatch(name) and isinstance(cells, dict)
        ):
            continue
        got = {}
        for a, val in cells.items():
            at = ref(a) if isinstance(a, str) else None
            val = _json_cached(val)
            if at is not None and val is not None:
                got[(at[1], at[2])] = val
        if got:
            out[name] = got
    return out


def _link_value(cl: Cell) -> Any:
    """The value a `_link_cell` holds."""
    return label_value(cl.text) if cl.type == LABEL else cl.val


def _json_cse(v: Any) -> tuple[int, int] | None:
    """A legacy array formula's ``[rows, cols]`` from JSON, or None if not a valid range."""
    if (
        isinstance(v, list)
        and len(v) == 2
        and all(type(n) is int for n in v)
        and 1 <= v[0] <= NROW
        and 1 <= v[1] <= NCOL
    ):
        return (v[0], v[1])
    return None


def _decode_layout(
    merges: Any, heights: Any
) -> tuple[list[tuple[int, int, int, int]], dict[int, float]]:
    """A JSON sheet's ``merges`` (``["A1:B2"]``) and ``heights``
    (``{"0": 30}``), dropping malformed entries."""
    out_m: list[tuple[int, int, int, int]] = []
    for text in merges if isinstance(merges, list) else []:
        if not isinstance(text, str) or ":" not in text:
            continue
        a, b = (ref(part) for part in text.split(":", 1))
        if a and b and a[0] + b[0] + 1 == len(text):
            m = (min(a[1], b[1]), min(a[2], b[2]), max(a[1], b[1]), max(a[2], b[2]))
            if m[:2] != m[2:]:
                out_m.append(m)
    out_h: dict[int, float] = {}
    for k, v in heights.items() if isinstance(heights, dict) else []:
        row_ok = isinstance(k, str) and k.isdigit() and int(k) < NROW
        if row_ok and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 409:
            out_h[int(k)] = float(v)
    return out_m, out_h


def _decode_rows(rows: Any) -> set[int]:
    """A JSON list of row indexes, dropping any off the grid."""
    items = rows if isinstance(rows, list) else []
    return {r for r in items if type(r) is int and 0 <= r < NROW}


def _filter_rows(sh: Sheet, tables: list[Table]) -> set[int]:
    """The rows under a filter with a criterion: the sheet's or a table's.

    Excel counts a hidden row there as filtered out, and any other as hidden
    by hand (`docs/dev/hidden-rows.md`).
    """
    spans: list[tuple[int, int]] = []
    af = sh.autofilter
    if af is not None and "<filterColumn" in af:
        m = re.search(r'\sref="([^"]+)"', af)
        box = _a1_box(m.group(1)) if m else None
        if box is not None:
            spans.append((box[1] + 1, box[3]))
    for t in tables:
        if t.sheet == sh.name and t.xml is not None and "<filterColumn" in t.xml:
            spans.append(t.data_rows())
    return {r for lo, hi in spans for r in range(lo, hi + 1)}


def _a1_box(text: str) -> tuple[int, int, int, int] | None:
    """``A1:D9`` (or ``A1``) as ``(c1, r1, c2, r2)``, or None."""
    a, _, b = text.partition(":")
    ra, rb = ref(a), ref(b or a)
    if ra is None or rb is None or ra[0] != len(a) or rb[0] != len(b or a):
        return None
    return (min(ra[1], rb[1]), min(ra[2], rb[2]), max(ra[1], rb[1]), max(ra[2], rb[2]))


def _shift_autofilter(xml: str, axis: str, pos: int, direction: int) -> str | None:
    """``<autoFilter>`` moved across a row or column insert/delete, or None
    once its header row or every column is gone. A filtered column keeps its
    criterion; a deleted one loses it. The sort state is dropped."""
    m = re.search(r'\sref="([^"]+)"', xml)
    box = _a1_box(m.group(1)) if m else None
    if m is None or box is None:
        return xml
    c1, r1, c2, r2 = box
    lo, hi = (r1, r2) if axis == "R" else (c1, c2)
    if direction > 0:
        nlo, nhi = lo + (lo >= pos), hi + (hi >= pos)
    else:
        if lo == hi == pos or (axis == "R" and pos == lo):
            return None
        nlo, nhi = lo - (lo > pos), hi - (hi >= pos)
    if (nlo, nhi) == (lo, hi):
        return xml
    xml = re.sub(r"<sortState\b.*?(?:/>|</sortState>)", "", xml, flags=re.S)
    if axis == "R":
        box = (c1, nlo, c2, nhi)
    else:
        box = (nlo, r1, nhi, r2)

        def column(fm: re.Match[str]) -> str:
            at = c1 + int(fm.group(2))
            if direction < 0 and at == pos:
                return ""
            at += direction if (at >= pos if direction > 0 else at > pos) else 0
            return fm.group(0).replace(fm.group(1), f'colId="{at - nlo}"', 1)

        xml = re.sub(
            r'<filterColumn\b[^>]*?(colId="(\d+)").*?(?:/>|</filterColumn>)',
            column,
            xml,
            flags=re.S,
        )
    span = f"{cellname(box[0], box[1])}:{cellname(box[2], box[3])}"
    return xml[: m.start(1)] + span + xml[m.end(1) :]


def _drop_spill_cell(cells: dict[tuple[int, int], Cell], pos: tuple[int, int]) -> None:
    """Remove a spill cell, leaving a styled blank when it has its own style."""
    own = cells[pos].xstyle
    if own is None:
        del cells[pos]
    else:
        blank = cells[pos] = Cell()
        blank.xstyle = own


def _copy_style(src: Cell, dst: Cell) -> None:
    """Copy the display style (number format and text style) of ``src`` to ``dst``."""
    dst.fmt, dst.fmtstr = src.fmt, src.fmtstr
    dst.bold, dst.italic, dst.underline = src.bold, src.italic, src.underline
    dst.xstyle = src.xstyle
    if src.type == FORMULA and dst.type == FORMULA:
        dst.legacy = src.legacy  # a copied formula keeps its evaluation rule
        dst.cse = src.cse


class Sheet:
    """A single named sheet's cell store, cycle set, and cursor.

    Workbook-level state (mode, code, named ranges, dep graph, etc.)
    lives on ``Grid``; each ``Sheet`` only owns the data that varies
    per-tab. ``Grid`` exposes ``_cells`` / ``cells`` / ``cc`` / ``cr`` /
    ``_circular`` as properties that delegate to ``sheets[active]`` so
    existing single-sheet code keeps working unchanged.
    """

    __slots__ = (
        "name",
        "_cells",
        "_circular",
        "cc",
        "cr",
        "tc",
        "tr",
        "widths",
        "merges",
        "heights",
        "hidden_rows",
        "filtered_rows",
        "autofilter",
        "model_lang",
        "model_backend",
        "model_text",
    )

    def __init__(self, name: str = "Sheet1") -> None:
        self.name: str = name
        self._cells: dict[tuple[int, int], Cell] = {}
        self._circular: set[tuple[int, int]] = set()
        self.cc: int = 0
        self.cr: int = 0
        # Frozen columns and rows: the first `tc` columns and `tr` rows stay
        # in view. Excel freezes each sheet on its own.
        self.tc: int = 0
        self.tr: int = 0
        # Per-column display widths in pixels, keyed by column index; absent
        # columns use the frontend's default. A *pixel* map is deliberately
        # not the same thing as `Grid.cw`, which is a uniform width in
        # character cells: the curses renderer lays columns out by multiplying
        # that one number and has no notion of a per-column size, so it
        # ignores this. Written by the web view, which does, and carried
        # through save/load so a resize survives the session.
        self.widths: dict[int, int] = {}
        # Merged ranges as (c1, r1, c2, r2), and row heights in points by row.
        # Kept for xlsx and JSON; neither view draws row heights.
        self.merges: list[tuple[int, int, int, int]] = []
        self.heights: dict[int, float] = {}
        # Solver model text that reads data items (`modelrun.py`). It is code:
        # a file holding one raises the trust prompt.
        self.model_lang: str = "pulp"
        # What runs the model: "builtin" (the PuLP subset on HiGHS) or "pulp"
        # (the PuLP library and its solvers; `modelrun.BACKENDS`).
        self.model_backend: str = "builtin"
        self.model_text: str = ""
        # Hidden rows, and the subset a filter hid; SUBTOTAL 1-11 skips only
        # those. Neither view hides them. `autofilter` is the sheet's xlsx
        # `<autoFilter>` element, written back as read.
        self.hidden_rows: set[int] = set()
        self.filtered_rows: set[int] = set()
        self.autofilter: str | None = None

    def model_json(self) -> dict[str, str]:
        """The model as saved: lang and text, plus the backend when not builtin."""
        out = {"lang": self.model_lang, "text": self.model_text}
        if self.model_backend != "builtin":
            out["backend"] = self.model_backend
        return out

    def load_model(self, m: Any) -> None:
        """Set the model from saved, untrusted data; a malformed entry is ignored."""
        if not isinstance(m, dict) or not isinstance(m.get("text"), str):
            return
        self.model_text = m["text"]
        lang = m.get("lang", "pulp")
        self.model_lang = lang if isinstance(lang, str) else "pulp"
        backend = m.get("backend", "builtin")
        self.model_backend = backend if isinstance(backend, str) else "builtin"


class Grid:
    def __init__(self) -> None:
        self.sheets: list[Sheet] = [Sheet()]
        self.active: int = 0
        self.vc: int = 0
        self.vr: int = 0
        self.fmt: str = ""
        self.changes: int = 0  # rises each time `dirty` is set
        self.dirty = 0
        self.cw: int = CW_DEFAULT
        # The workbook's default font as (face, size), from an xlsx; None is
        # whatever the writer uses (OpenXLSX: Calibri 12).
        self.font: tuple[str, float] | None = None
        # Iterative calculation as (max iterations, max change), from xlsx
        # `calcPr`; None gives a circular reference `#CIRC!`.
        self.iterate: tuple[int, float] | None = None
        self.filename: str | None = None
        # The hash of each file as last loaded or saved here, by real path.
        self._on_disk: dict[str, str] = {}
        self.names: list[NamedRange] = []
        self.tables: list[Table] = []
        # The sheets an xlsx cached from the workbooks it links to, keyed by
        # `[N]Sheet` casefolded. Read-only; formulas reach them by name.
        self.links: dict[str, Sheet] = {}
        # The xlsx's externalLink parts, in `[N]` order, written back on save.
        self.link_parts: list[_LinkPart] = []
        # Author and creation date of the xlsx this was loaded from, written back.
        self.xlsx_origin = ("", "")
        # Named ranges bound into the PYTHON-mode eval globals on the last
        # recalc, so a name that disappears can be unbound again.
        # Workbook-persistent LP model definitions. Maps a user-chosen
        # name (or "default" for the convention slot) to an OptModel
        # holding the spec strings the user typed for sense/objective/
        # vars/constraints/bounds. Loaded from "models" in the JSON;
        # serialized back on jsonsave; consumed by the `:opt` dispatcher.
        self.models: dict[str, Any] = {}
        # Defined names read as model data, keyed by name (`dataitems.py`).
        self.data_items: dict[str, Any] = {}
        self.code: str = ""
        # A file's code block that the load policy refused. Never executed;
        # jsonsave writes it back so saving does not delete it.
        self.withheld_code: str = ""
        # False when the load policy refused the file's Python: PYTHON-mode
        # formulas are `eval()`ed, so they are withheld along with the code.
        self.python_trusted: bool = True
        # Why the last load or save returned -1, and what the last load dropped.
        self.io_error: str | None = None
        self.load_warnings: list[str] = []
        self.mc: int = -1
        self.mr: int = -1
        self._eval_globals: dict[str, Any] = _make_eval_globals()
        self.requires: list[str] = []
        self.libs: list[str] = []
        self._module_errors: list[str] = []
        self.code_error: str | None = None
        # The code block's functions as the last recalc defined them, for
        # formula completion: bare names, called as `py.name` in HYBRID.
        self.code_functions: dict[str, Any] = {}
        self._mode: Mode = Mode.PYTHON
        # Topological recalc bookkeeping. Workbook-wide dep graph keyed by
        # (sheet, c, r) 3-tuples; `sheet` is the sheet name, never None for
        # entries that _refresh_deps installs (only `extract_refs` may emit
        # None transiently for unsheeted refs, but `_refresh_deps` always
        # passes a concrete sheet via formula_sheet). A multi-cell range is
        # one `RangeKey` node, shared by its consumers; it lives in `_ranges`
        # while it has a subscriber. Its cells are found through `_ranges`,
        # not listed as edges.
        self._dep_of: dict[DepKey, set[DepKey]] = {}
        self._subscribers: dict[DepKey, set[DepKey]] = {}
        self._ranges: RangeIndex = RangeIndex()
        # Parsed name formulas, keyed by (text, pow_right).
        self._name_asts: dict[tuple[str, bool], Any] = {}
        # A scratch cell `_used_extent` ignores, such as `cli.run_eval`'s.
        self._extent_skip: tuple[str, int, int] | None = None
        self._volatile: set[tuple[str | None, int, int]] = set()
        # `_recalc_topo`'s closure, order and cycle cells per dirty set; emptied
        # by every graph change. A sweep recalcs the same inputs per case.
        self._topo_cache: dict[Any, Any] = {}
        # Cells in or downstream of a cycle at the last recalc.
        self._cycle_cells: set[tuple[str | None, int, int]] = set()
        # Anchors currently rejected with #SPILL!. A blocked anchor has no
        # dependency on the cell blocking it, so any edit re-attempts every
        # blocked anchor -- cheap, since the set is normally empty.
        self._spill_blocked: set[tuple[str | None, int, int]] = set()
        # Anchors spilling only the used rows of a whole column, to the (rows,
        # cols) Excel's spill covers. An edit or spill into that area re-checks one.
        self._spill_tails: dict[tuple[str | None, int, int], tuple[int, int]] = {}
        # True means the graph matches the cells. Set by `_rebuild_dep_graph`,
        # kept by `_refresh_deps`/`_clear_deps`; cleared by any change the
        # incremental path misses (mode, `clear_all`, sheet rename/removal).
        # While False, the next recalc is a full one, which always rebuilds.
        self._dep_graph_built: bool = False

    @property
    def dirty(self) -> int:
        """1 if the workbook has unsaved changes. Every edit sets it."""
        return self._unsaved

    @dirty.setter
    def dirty(self, value: int) -> None:
        self._unsaved = value
        if value:
            self.changes += 1

    @property
    def mode(self) -> Mode:
        return self._mode

    @mode.setter
    def mode(self, value: Mode) -> None:
        # PYTHON mode maintains no graph, so any switch leaves it stale.
        # Cached ASTs go too: `^` groups differently in EXCEL and HYBRID.
        if value != self._mode:
            self._dep_graph_built = False
            for sh in self.sheets:
                for cl in sh._cells.values():
                    cl.ast = None
                    cl.ast_text = ""
        self._mode = value

    # -- Per-sheet state delegated to the active sheet --

    @property
    def _active(self) -> Sheet:
        return self.sheets[self.active]

    @property
    def _cells(self) -> dict[tuple[int, int], Cell]:
        return self._active._cells

    @_cells.setter
    def _cells(self, new_cells: dict[tuple[int, int], Cell]) -> None:
        self._active._cells = new_cells

    @property
    def cells(self) -> _CellsProxy:
        return _CellsProxy(self._active._cells)

    @property
    def cc(self) -> int:
        return self._active.cc

    @cc.setter
    def cc(self, value: int) -> None:
        self._active.cc = value

    @property
    def cr(self) -> int:
        return self._active.cr

    @cr.setter
    def cr(self, value: int) -> None:
        self._active.cr = value

    @property
    def tc(self) -> int:
        return self._active.tc

    @tc.setter
    def tc(self, value: int) -> None:
        self._active.tc = value

    @property
    def tr(self) -> int:
        return self._active.tr

    @tr.setter
    def tr(self, value: int) -> None:
        self._active.tr = value

    @property
    def _circular(self) -> set[tuple[int, int]]:
        return self._active._circular

    @_circular.setter
    def _circular(self, value: set[tuple[int, int]]) -> None:
        self._active._circular = value

    # -- Sheet management --

    def sheet_names(self) -> list[str]:
        return [s.name for s in self.sheets]

    def add_sheet(self, name: str) -> Sheet:
        """Append a new sheet. Returns the sheet.

        NOTE (phase 1): the dep graph keys are still ``(c, r)`` tuples
        and do not carry sheet identity. Until phase 2 (sheet-qualified
        references) lands, formulas on different sheets that touch the
        same ``(c, r)`` collide in the dep graph. Treat multi-sheet
        workbooks as preview-only until then.
        """
        if self._sheet_by_name(name) is not None:
            raise ValueError(f"sheet {name!r} already exists")
        # Checked here, not only at xlsx export, so a workbook never holds a
        # name it cannot be saved under. A loaded file's names are kept as is.
        err = _sheet_name_error(name)
        if err:
            raise ValueError(err)
        sh = Sheet(name=name)
        self.sheets.append(sh)
        self._dep_graph_built = False  # formulas that already name it now resolve
        return sh

    def remove_sheet(self, name: str) -> None:
        if len(self.sheets) <= 1:
            raise ValueError("cannot remove the last sheet")
        idx = next((i for i, s in enumerate(self.sheets) if s.name == name), -1)
        if idx < 0:
            raise KeyError(name)
        order = [s.name for s in self.sheets]
        del self.sheets[idx]
        self.tables = [t for t in self.tables if t.sheet != name]
        self.names = [nr for nr in self.names if nr.scope != name]  # as Excel

        def shrink(first: str, last: str) -> tuple[str, str] | str | None:
            # As Excel: a deleted end moves inward; a span of only it is #REF!.
            folded = [n.casefold() for n in order]
            try:
                i, j = folded.index(first.casefold()), folded.index(last.casefold())
            except ValueError:
                return None
            if name not in (order[i], order[j]):
                return None
            rest = [n for n in order[min(i, j) : max(i, j) + 1] if n != name]
            if not rest:
                return "#REF!"
            return (rest[0], rest[-1]) if i <= j else (rest[-1], rest[0])

        # As Excel: `=Sheet1!A2*2` becomes `=#REF!*2`, so a later sheet of the
        # same name does not revive it.
        for sh in self.sheets:
            for cl in sh._cells.values():
                if cl.type == FORMULA:
                    if self.mode != Mode.PYTHON:
                        cl.text = _rewrite_span_quals(cl.text, shrink)
                    new = _rewrite_refs_on_sheet(
                        cl.text, sh.name, name, lambda a, b: None, self.mode != Mode.PYTHON
                    )
                    if new is not None:
                        cl.text = new
        for nr in self.names:
            if nr.formula is not None:
                nr.formula = _rewrite_span_quals(nr.formula, shrink)
                new = _rewrite_refs_on_sheet(nr.formula, "", name, lambda a, b: None, True)
                if new is not None:
                    nr.formula = new
        self._dep_graph_built = False
        if self.active >= len(self.sheets):
            self.active = len(self.sheets) - 1
        elif self.active > idx:
            self.active -= 1

    def move_sheet(self, name: str, new_idx: int) -> None:
        """Reorder ``name`` to ``new_idx`` (zero-based).

        Active-sheet identity is preserved: if the active sheet is the
        one being moved, it follows; if some other sheet is active, its
        index is recomputed so the same sheet stays active.

        Dep graph keys carry sheet names rather than indices, so
        reordering doesn't invalidate the graph -- no rebuild needed.
        """
        if not (0 <= new_idx < len(self.sheets)):
            raise IndexError(new_idx)
        cur_idx = next((i for i, s in enumerate(self.sheets) if s.name == name), -1)
        if cur_idx < 0:
            raise KeyError(name)
        if cur_idx == new_idx:
            return
        active_sheet = self._active
        sh = self.sheets.pop(cur_idx)
        self.sheets.insert(new_idx, sh)
        # Restore active by identity.
        self.active = self.sheets.index(active_sheet)
        self._dep_graph_built = False  # a 3D reference spans sheets by position

    def rename_sheet(self, old: str, new: str) -> None:
        """Rename a sheet and rewrite formula text that references the old name.

        Walks every formula cell on every sheet and rewrites any
        ``<old>!`` sheet prefix to ``<new>!``. Skips matches inside
        double-quoted string literals so a user formula like
        ``="Other!A1"`` is left untouched. Named ranges bound to ``old``
        follow it. The dep graph is marked stale; the caller recalcs.
        """
        if old == new:
            return
        clash = self._sheet_by_name(new)
        target = next((s for s in self.sheets if s.name == old), None)
        if clash is not None and clash is not target:
            raise ValueError(f"sheet {new!r} already exists")
        if target is None:
            raise KeyError(old)
        err = _sheet_name_error(new)
        if err:
            raise ValueError(err)
        target.name = new
        folded = old.casefold()

        def renamed(a: str, b: str) -> tuple[str, str] | None:
            if folded not in (a.casefold(), b.casefold()):
                return None
            return (new if a.casefold() == folded else a, new if b.casefold() == folded else b)

        # Rewrite formula text that references the old sheet name.
        for sh in self.sheets:
            for cl in sh._cells.values():
                if cl.type != FORMULA:
                    continue
                rewritten = cl.text
                if self.mode != Mode.PYTHON:
                    rewritten = _rewrite_span_quals(rewritten, renamed)
                rewritten = _rewrite_sheet_prefix(rewritten, old, new)
                if rewritten != cl.text:
                    cl.text = rewritten
                    cl.ast = None
                    cl.ast_text = ""
        for t in self.tables:
            if t.sheet == old:
                t.sheet = new
        for nr in self.names:
            if nr.sheet == old:
                nr.sheet = new
            if nr.scope == old:
                nr.scope = new
            if nr.formula is not None:
                nr.formula = _rewrite_sheet_prefix(
                    _rewrite_span_quals(nr.formula, renamed), old, new
                )
        self._dep_graph_built = False

    def set_active(self, name_or_idx: str | int) -> None:
        if isinstance(name_or_idx, int):
            if not (0 <= name_or_idx < len(self.sheets)):
                raise IndexError(name_or_idx)
            self.active = name_or_idx
            return
        idx = next((i for i, s in enumerate(self.sheets) if s.name == name_or_idx), -1)
        if idx < 0:
            raise KeyError(name_or_idx)
        self.active = idx

    def next_sheet(self) -> None:
        """Advance the active sheet by one, wrapping at the end. No-op
        on a single-sheet workbook."""
        n = len(self.sheets)
        if n <= 1:
            return
        self.active = (self.active + 1) % n

    def prev_sheet(self) -> None:
        """Retreat the active sheet by one, wrapping at the start.
        No-op on a single-sheet workbook."""
        n = len(self.sheets)
        if n <= 1:
            return
        self.active = (self.active - 1) % n

    def load_lib(self, name: str) -> None:
        """Load a formula lib's builtins into the eval namespace."""
        if not name:
            return
        from .libs import get_lib_builtins

        self._eval_globals.update(get_lib_builtins(name))

    def _apply_mode_libs(self) -> None:
        if self.mode in (Mode.EXCEL, Mode.HYBRID) and "xlsx" not in self.libs:
            self.libs.append("xlsx")
            self.load_lib("xlsx")

    def validate_for_mode(self, target: Mode) -> list[str]:
        if target == Mode.PYTHON:
            return self._table_refs_for_python()
        from .formula import parse
        from .formula.errors import FormulaError

        errors: list[str] = []
        if target == Mode.EXCEL and self.code:
            errors.append("EXCEL mode forbids code blocks; clear the code first")
        for (c, r), cl in self._cells.items():
            if cl.type != FORMULA:
                continue
            text = cl.text[1:] if cl.text.startswith("=") else cl.text
            try:
                ast = parse(text, pow_right=target == Mode.HYBRID)
            except FormulaError as e:
                errors.append(f"{cellname(c, r)}: {e}")
                continue
            if target == Mode.EXCEL and _ast_has_pycall(ast):
                errors.append(f"{cellname(c, r)}: py.* calls not allowed in EXCEL")
            # Excel refuses a bare `[Qty]` outside a table with that column, and
            # here it is more likely Python: `[x for x in xs]`.
            for n in _bare_struct_refs(ast):
                if self._table_ref(n, self._active.name, (c, r)) is ExcelErrorType.REF:
                    errors.append(f"{cellname(c, r)}: [{n.col1}] is not a column of a table here")
                    break
        return errors

    def load_requires(self, modules: list[str], allow_unknown: bool = False) -> None:
        """Load required modules into the eval namespace.

        ``allow_unknown`` passes through to ``load_modules``: unclassified
        modules are refused unless the caller has explicitly approved them.
        """
        if not modules:
            return
        mods, errors = load_modules(modules, allow_unknown=allow_unknown)
        self._eval_globals.update(mods)
        self._module_errors = errors

    def cell(self, c: int, r: int) -> Cell | None:
        if 0 <= c < NCOL and 0 <= r < NROW:
            return self._cells.get((c, r))
        return None

    def _ensure_cell(self, c: int, r: int) -> Cell:
        """Return the cell at (c, r), creating it if it doesn't exist."""
        key = (c, r)
        cl = self._cells.get(key)
        if cl is None:
            cl = Cell()
            self._cells[key] = cl
        return cl

    def clear_all(self) -> None:
        """Remove all cells from the active sheet."""
        self._cells.clear()
        self._dep_graph_built = False

    def _clear_deps(self, key: DepKey) -> None:
        """Drop `key` from forward + reverse indexes and the volatile set."""
        old = self._dep_of.pop(key, None)
        if old is not None or key in self._volatile:
            self._topo_cache.clear()
        if old is not None:
            for d in old:
                subs = self._subscribers.get(d)
                if subs is not None:
                    subs.discard(key)
                    if not subs:
                        del self._subscribers[d]
                        if isinstance(d, RangeKey):
                            self._ranges.discard(d)  # last consumer gone
        if not isinstance(key, RangeKey):
            self._volatile.discard(key)

    def _register_deps(
        self,
        key: tuple[str | None, int, int],
        deps: set[DepKey],
        volatile: bool,
    ) -> None:
        """Install forward + reverse edges for `key` from `deps`."""
        # A qualifier matches its sheet in any case; key the edge by the real name.
        # `key` already carries one, so only other spellings need resolving.
        own = key[0]
        canon = {s: self._canon_sheet(s) for s in {d[0] for d in deps if d[0] != own}}
        if any(canon[s] != s for s in canon):
            canon[own] = own
            deps = {
                d._replace(sheet=canon[d.sheet])
                if isinstance(d, RangeKey)
                else (canon[d[0]], d[1], d[2])
                for d in deps
            }
        if deps or volatile:
            self._topo_cache.clear()
        if deps:
            self._dep_of[key] = deps
            for d in deps:
                subs = self._subscribers.setdefault(d, set())
                if isinstance(d, RangeKey):
                    self._ranges.add(d)
                subs.add(key)
        if volatile:
            self._volatile.add(key)

    def _rebuild_dep_graph(self) -> None:
        """Discard `_dep_of`/`_subscribers`/`_volatile` and rebuild from scratch.

        Used when bulk operations move cells around in the grid (insert/
        delete row or column, swap, replicate) or when entering a mode
        whose recalc consumes the graph (EXCEL/HYBRID from LEGACY).
        Cost is O(formulas across all sheets) -- a single AST walk per
        formula cell.
        """
        self._dep_of.clear()
        self._subscribers.clear()
        self._ranges.clear()
        self._volatile.clear()
        self._topo_cache.clear()
        self._spill_blocked.clear()
        self._spill_tails.clear()
        named = self._dep_named_ranges()
        for s in self.sheets:
            for (c, r), cl in s._cells.items():
                if cl.type == FORMULA:
                    self._refresh_deps(c, r, cl, sheet=s.name, named=named)
                elif cl.type == SPILL and cl.spill_parent is not None:
                    self._register_deps((s.name, c, r), {(s.name, *cl.spill_parent)}, False)
        self._dep_graph_built = True

    def _refresh_deps(
        self,
        c: int,
        r: int,
        cl: Cell,
        sheet: str | None = None,
        named: dict[str, Any] | None = None,
    ) -> None:
        """Recompute the dep graph for one cell. Call after writing the cell.

        Parses the formula text if the AST cache is stale, extracts the
        static read set, and updates `_dep_of` / `_subscribers` / `_volatile`.
        Non-formula cells get their entries cleared. LEGACY mode skips
        graph maintenance entirely -- it uses fixed-point recalc, not topo.

        ``sheet`` defaults to the active sheet's name. Pass it explicitly
        from ``_rebuild_dep_graph`` when iterating non-active sheets.
        """
        if self.mode == Mode.PYTHON:
            return
        if sheet is None:
            sheet = self._active.name
        key = (sheet, c, r)
        self._clear_deps(key)
        if cl.type != FORMULA:
            return
        text = cl.text[1:] if cl.text.startswith("=") else cl.text
        if cl.ast is None or cl.ast_text != text:
            cl.ast_text = text
            try:
                cl.ast = parse(text, pow_right=self._mode == Mode.HYBRID)
            except FormulaError:
                cl.ast = None
        if cl.ast is None:
            return
        if named is None:
            named = self._dep_named_ranges()
        ast = cl.ast
        if self.tables and "[" in text:
            ast = _resolve_struct_refs(ast, lambda n: self._table_ref(n, sheet, (c, r)))
        deps = extract_deps(ast, named, formula_sheet=sheet, sheet_span=self._sheet_span)
        volatile = has_dynamic_refs(cl.ast, named)
        self._register_deps(key, deps, volatile)

    def _setcell_no_recalc(self, c: int, r: int, text: str) -> bool:
        """Set a single cell without triggering recalc. Returns True if grid changed."""
        if not (0 <= c < NCOL and 0 <= r < NROW):
            return False
        if not text:
            old = self._cells.get((c, r))
            if old is None or (old.type == EMPTY and old.xstyle is not None):
                return False
            del self._cells[(c, r)]
            if old.xstyle is not None:
                kept = self._ensure_cell(c, r)
                kept.xstyle = old.xstyle
            self._clear_deps((self._active.name, c, r))
            self.dirty = 1
            return True

        cl = self._ensure_cell(c, r)
        cl.arr = None
        cl.arr_cols = None
        cl.matrix = None
        cl.sval = None
        cl.spill_parent = None
        cl.spill_shape = None
        # A formula result carries its error here; the literal or label
        # replacing it has none. `_store_formula_result` rewrites this for a
        # formula, so clearing unconditionally only affects the other two --
        # which previously kept the error of whatever formula they replaced.
        cl.err = None
        cl.err_msg = None
        cl.text = text
        cl.legacy = False
        cl.cse = None
        cl.cached = None
        self.dirty = 1

        if text.startswith("="):
            cl.type = FORMULA
        elif (num := parse_number(text.rstrip())) is not None:
            cl.val = num
            cl.type = NUM
        elif self.mode != Mode.PYTHON and (const := _constant(text)) is not None:
            cl.type = NUM
            cl.text, cl.val, cl.sval, cl.err = const
        else:
            cl.type = LABEL
            cl.val = 0
        # An unbuilt graph is rebuilt whole by the next recalc.
        if self._dep_graph_built:
            self._refresh_deps(c, r, cl)
        return True

    def _spill_predirty(self, c: int, r: int) -> set[tuple[int, int]]:
        """Handle the spill side-effects of overwriting the active-sheet
        cell (c, r), *before* it is written.

        If (c, r) is a spill cell, its anchor must recompute (to notice the
        blockage and go #SPILL!). If (c, r) is a spilling anchor, its spill
        is torn down here -- the write is about to clear ``spill_shape``, so
        ``_apply_spill`` could not do it later -- and the removed positions
        are returned, so recalc recomputes their consumers on every sheet.
        """
        if self.mode == Mode.PYTHON:
            return set()
        sheet = self._active.name
        cells = self._active._cells
        extra = set(self._tails_over(sheet, c, r))
        cl = cells.get((c, r))
        if cl is None:
            return extra
        if cl.type == SPILL and cl.spill_parent is not None:
            extra.add(cl.spill_parent)
        if cl.spill_shape is not None:
            extra.update(self._spill_positions(c, r, cl.spill_shape))
            self._clear_spill(sheet, c, r, cl)
        return extra

    def _blocked_anchors_active(self) -> set[tuple[int, int]]:
        """Blocked anchors on the active sheet, as (c, r) -- re-attempted on
        every edit since an edit may have cleared what blocked them."""
        name = self._active.name
        return {(c, r) for (s, c, r) in self._spill_blocked if s == name}

    def setcell(self, c: int, r: int, text: str) -> None:
        extra = self._spill_predirty(c, r) | self._blocked_anchors_active()
        if self._setcell_no_recalc(c, r, text) or not text:
            if self.tables and self._sync_table_headers({(c, r)}):
                self.recalc()
            else:
                self.recalc({(c, r)} | extra)
        elif extra:
            self.recalc(extra)

    def setcells_bulk(self, cells: Iterable[tuple[int, int, str]]) -> None:
        """Set many cells, deferring recalc until all are written.

        Each tuple is (col, row, text). Out-of-bounds entries are ignored.
        Roughly N x faster than calling setcell() N times because recalc()
        runs once instead of after every cell.
        """
        changed: set[tuple[int, int]] = set()
        written: set[tuple[int, int]] = set()
        for c, r, text in cells:
            changed |= self._spill_predirty(c, r)
            written.add((c, r))
            if self._setcell_no_recalc(c, r, text):
                changed.add((c, r))
        if self.tables and self._sync_table_headers(written):
            self.recalc()
        elif changed:
            self.recalc(changed | self._blocked_anchors_active())

    def recalc(self, dirty: set[tuple[int, int]] | None = None) -> None:
        if self.mode == Mode.PYTHON:
            self._recalc_python()
            return
        # `dirty` arrives as (c, r) 2-tuples on the active sheet; promote to
        # workbook keys once, then run the topo pass in a bounded fixpoint so
        # spills whose shape changed can recompute their new/old consumers.
        active_name = self._active.name
        if not self._dep_graph_built:
            dirty = None
        dirty3: set[tuple[str | None, int, int]] | None = (
            None if dirty is None else {(active_name, c, r) for (c, r) in dirty}
        )
        if dirty3 is not None and self.iterate is not None:
            dirty3 |= self._cycle_cells
        deadline = time.monotonic() + RECALC_TIME_LIMIT
        for _ in range(_MAX_SPILL_PASSES):
            spill_changed = self._recalc_topo(dirty3, deadline)
            if not spill_changed:
                break
            dirty3 = spill_changed

    def _recalc_python(self) -> None:
        # Derive the evaluation namespace fresh from the clean base on every
        # pass. `self._eval_globals` holds the base builtins plus whatever
        # `load_lib`/`load_requires` added, and user code is never executed into
        # it -- the same discipline `_build_py_registry` already uses for HYBRID.
        #
        # Executing into the persistent dict instead let definitions outlive the
        # code block that made them: clearing `code` left `f` callable and `=f()`
        # still answering, and a replacement block inherited whatever the old one
        # had defined but it did not. It also leaked those names into the
        # `builtins` handed to EXCEL/HYBRID evaluation, so a mode switch carried
        # them along. A copy costs one shallow dict per recalc.
        g = dict(self._eval_globals)
        self.code_functions = {}

        if not self.python_trusted:
            from .formula.errors import ExcelError as _XE

            for cl in (cl for sh in self.sheets for cl in sh._cells.values()):
                if cl.type == FORMULA:
                    cl.arr = None
                    cl.arr_cols = None
                    cl.matrix = None
                    cl.val = float("nan")
                    cl.err = _XE.NA
                    cl.err_msg = UNTRUSTED_MSG
            return

        if self.code:
            valid, msg = validate_code(self.code)
            if not valid:
                self.code_error = f"code rejected: {msg}"
            else:
                try:
                    exec(self.code, g)  # noqa: S102
                    self.code_error = None
                except Exception as exc:  # noqa: BLE001
                    self.code_error = f"{type(exc).__name__}: {exc}"
                self.code_functions = {
                    k: v
                    for k, v in g.items()
                    if callable(v) and not k.startswith("_") and k not in self._eval_globals
                }
        else:
            self.code_error = None

        # Every sheet, not only the active one: PYTHON formulas read their own
        # sheet by bare cell name, so each is evaluated with its sheet active.
        saved = self.active
        try:
            for i in range(len(self.sheets)):
                self.active = i
                self._recalc_python_sheet(dict(g))
        finally:
            self.active = saved

    def _recalc_python_sheet(self, g: dict[str, Any]) -> None:
        """Evaluate the active sheet's formulas in namespace ``g`` until they settle."""
        self._circular = set()
        # A value moves at least one link per pass, so an acyclic chain needs up
        # to one pass per formula. Past 100 passes, an unchanged set of changing
        # cells means a cycle: an acyclic graph cannot repeat that set.
        n_formulas = sum(1 for cl in self._cells.values() if cl.type == FORMULA)
        changed_cells: set[tuple[int, int]] = set()
        prev_changed: set[tuple[int, int]] = set()
        for npass in range(max(100, n_formulas + 1)):
            if npass >= 100 and changed_cells == prev_changed:
                break
            prev_changed = changed_cells
            changed_cells = set()

            # Inject cell values (only populated cells)
            for (c, r), cl in self._cells.items():
                if cl.type == EMPTY or cl.type == LABEL:
                    continue
                name = cellname(c, r)
                if cl.matrix is not None:
                    g[name] = cl.matrix
                elif cl.arr is not None and len(cl.arr) > 0:
                    g[name] = Vec(cl.arr, cols=cl.arr_cols)
                else:
                    g[name] = cl.val

            # Inject named ranges (PYTHON mode). A sheet-qualified name reads
            # from that sheet; a sheet-agnostic one from the active sheet.
            from .formula.evaluator import TRIM_CELLS

            extent = functools.cache(self._used_extent)  # only if a range needs it
            # A name scoped to the active sheet replaces the workbook's.
            here = self._active.name
            for nr in sorted(self.names, key=lambda n: n.scope is not None):
                if nr.formula is not None or nr.scope not in (None, here):
                    continue  # EXCEL-grammar text; PYTHON mode has no parser for it
                nr_cells = self._sheet_cells(nr.sheet) if nr.sheet else self._cells
                c2, r2 = nr.c2, nr.r2
                if (c2 - nr.c1 + 1) * (r2 - nr.r1 + 1) > TRIM_CELLS:
                    ec, er = extent()
                    c2, r2 = min(c2, max(nr.c1, ec)), min(r2, max(nr.r1, er))
                data = []
                for r in range(nr.r1, r2 + 1):
                    for c in range(nr.c1, c2 + 1):
                        cl2 = nr_cells.get((c, r))
                        if cl2 and cl2.type not in (EMPTY, LABEL):
                            data.append(cl2.val)
                        else:
                            data.append(0.0)
                g[nr.name] = Vec(data)

            # Evaluate formulas (only formula cells)
            for (fc, fr), cl in self._cells.items():
                if cl.type != FORMULA:
                    continue
                formula = cl.text
                if formula.startswith("="):
                    formula = formula[1:]
                # Strip $ signs
                stripped = formula.replace("$", "")
                evalbuf = _expand_ranges(stripped, extent)
                oldval = cl.val
                old_matrix = cl.matrix
                valid, vmsg = validate_formula(evalbuf)
                # A deleted reference: `eval` would read `#REF!` as a comment.
                ref_err = "#REF!" in evalbuf and _has_ref_error(evalbuf)
                if ref_err or not valid:
                    from .formula.errors import ExcelError as _XE

                    cl.arr = None
                    cl.arr_cols = None
                    cl.matrix = None
                    cl.val = float("nan")
                    cl.err = _XE.REF if ref_err else _XE.NAME
                    cl.err_msg = "reference to a deleted cell or sheet" if ref_err else vmsg
                else:
                    cl.err = None
                    cl.err_msg = None
                    try:
                        result = eval(evalbuf, g)  # noqa: S307
                        from .formula.errors import ExcelError as _XE

                        if isinstance(result, _XE):
                            cl.matrix = None
                            cl.arr = None
                            cl.arr_cols = None
                            cl.val = float("nan")
                            cl.err = result
                        elif _is_dataframe(result):
                            cl.matrix = result
                            cl.arr = None
                            cl.arr_cols = None
                            try:
                                cl.val = float(result.iloc[0, 0])
                            except (TypeError, ValueError, IndexError):
                                cl.val = float("nan")
                        elif _is_series(result):
                            cl.matrix = result.to_frame()
                            cl.arr = None
                            cl.arr_cols = None
                            try:
                                cl.val = float(result.iloc[0])
                            except (TypeError, ValueError, IndexError):
                                cl.val = float("nan")
                        elif _is_ndarray(result):
                            if result.ndim == 0:
                                cl.matrix = None
                                cl.arr = None
                                cl.arr_cols = None
                                cl.val = float(result)
                            else:
                                cl.matrix = result
                                cl.arr = None
                                cl.arr_cols = None
                                try:
                                    cl.val = float(result.flat[0])
                                except (TypeError, ValueError):
                                    cl.val = float("nan")
                        elif isinstance(result, Vec):
                            cl.matrix = None
                            result, cl.spill_full = _spill_extent(result)
                            cl.arr = list(result.data)
                            cl.arr_cols = result.cols
                            cl.val = result.data[0] if result.data else float("nan")
                        else:
                            cl.matrix = None
                            cl.arr = None
                            cl.arr_cols = None
                            cl.val = float(result)
                    except Exception as exc:  # noqa: BLE001
                        from .formula.errors import ExcelError as _XE

                        cl.arr = None
                        cl.arr_cols = None
                        cl.matrix = None
                        cl.val = float("nan")
                        cl.err = _XE.VALUE
                        cl.err_msg = f"{type(exc).__name__}: {exc}"
                both_nan = (
                    isinstance(cl.val, float)
                    and math.isnan(cl.val)
                    and isinstance(oldval, float)
                    and math.isnan(oldval)
                )
                matrix_changed = False
                if cl.matrix is not None or old_matrix is not None:
                    if cl.matrix is None or old_matrix is None:
                        matrix_changed = True
                    elif _is_dataframe(cl.matrix) and _is_dataframe(old_matrix):
                        try:
                            matrix_changed = not cl.matrix.equals(old_matrix)
                        except Exception:
                            matrix_changed = cl.matrix is not old_matrix
                    else:
                        try:
                            import numpy as _np  # noqa: I001

                            matrix_changed = not _np.array_equal(cl.matrix, old_matrix)
                        except ImportError:
                            matrix_changed = cl.matrix is not old_matrix
                if (cl.val != oldval and not both_nan) or matrix_changed:
                    changed_cells.add((fc, fr))

            if not changed_cells:
                break

        # Mark cells that never stabilized as circular references
        if changed_cells:
            self._circular = set(changed_cells)

        # Detect stable self-references (cells whose formula references
        # their own value, directly or via range, but converge at 0).
        # Strip address-only function calls first -- ROW(A6)/ROWS(A1:B10)
        # use the address, not the value, so a self-reference inside their
        # arg is not a real cycle.
        _addr_only_re = re.compile(r"(?i)\b(ROW|COLUMN|ROWS|COLUMNS)\s*\([^()]*\)")
        extent = functools.cache(self._used_extent)
        for (c, r), cl in self._cells.items():
            if cl.type != FORMULA:
                continue
            name = cellname(c, r)
            formula = cl.text[1:] if cl.text.startswith("=") else cl.text
            stripped = _addr_only_re.sub("", _strip_literals(formula.replace("$", "")))
            expanded = _expand_ranges(stripped, extent)
            if re.search(r"\b" + re.escape(name) + r"\b", expanded):
                self._circular.add((c, r))

        if self._circular:
            from .formula.errors import ExcelError as _XE

            for pos in self._circular:
                circ = self._cells.get(pos)
                if circ:
                    circ.arr = None
                    circ.arr_cols = None
                    circ.matrix = None
                    circ.val = float("nan")
                    circ.err = _XE.CIRC
                    circ.err_msg = None

    def _build_py_registry(self) -> dict[str, Any]:
        if self.mode == Mode.HYBRID:
            self.code_functions = {}
        if self.mode != Mode.HYBRID or not self.code:
            self.code_error = None
            return {}
        valid, msg = validate_code(self.code)
        if not valid:
            self.code_error = f"code rejected: {msg}"
            return {}
        ns: dict[str, Any] = dict(self._eval_globals)
        try:
            exec(self.code, ns)  # noqa: S102
            self.code_error = None
        except Exception as exc:  # noqa: BLE001
            self.code_error = f"{type(exc).__name__}: {exc}"
            return {}
        base_keys = set(self._eval_globals.keys())
        registry: dict[str, Any] = {}
        for k, v in ns.items():
            if k.startswith("_") or k in base_keys:
                continue
            if callable(v):
                registry[k] = v
        self.code_functions = registry
        return registry

    def _build_named_ranges(self) -> dict[str, Any]:
        from .formula.ast_nodes import CellRef as F_CellRef
        from .formula.ast_nodes import RangeRef as F_RangeRef

        named: dict[str, Any] = {}
        for nr in self.names:
            if nr.formula is not None:
                node = self._name_ast(nr.formula)
                if node is not None:
                    named[nr.key] = node
                continue
            start = F_CellRef(nr.c1, nr.r1, False, False, sheet=nr.sheet)
            if nr.c1 == nr.c2 and nr.r1 == nr.r2:
                named[nr.key] = start
            else:
                end = F_CellRef(nr.c2, nr.r2, False, False, sheet=nr.sheet)
                named[nr.key] = F_RangeRef(start, end)
        for t in self.tables:
            d1, d2 = t.data_rows()
            # A table's bare name is its data rows: `=SUM(Table1)`.
            named.setdefault(
                t.name,
                F_RangeRef(
                    F_CellRef(t.c1, d1, False, False, sheet=t.sheet),
                    F_CellRef(t.c2, d2, False, False, sheet=t.sheet),
                ),
            )
        return named

    def table_header_tables(self, c1: int, r1: int, c2: int, r2: int) -> list[Table]:
        """The active sheet's tables with a header cell in the rectangle."""
        name = self._active.name
        return [
            t
            for t in self.tables
            if t.sheet == name and t.header and r1 <= t.r1 <= r2 and c1 <= t.c2 and t.c1 <= c2
        ]

    def _table_refs_for_python(self) -> list[str]:
        """Formulas that read a table. PYTHON mode has no table syntax:
        `T[Qty]` there is a subscript, so a switch would change what they mean."""
        from .formula import lexer as lx

        keys = {t.name.casefold() for t in self.tables}
        errors: list[str] = []
        for sh in self.sheets:
            for (c, r), cl in sh._cells.items():
                if cl.type != FORMULA or "[" not in cl.text:
                    continue
                try:
                    toks = lx.tokenize(cl.text)
                except FormulaError:
                    continue
                for t in toks:
                    if t.kind != lx.STRUCT:
                        continue
                    name = t.value[0]
                    if name is None:
                        hit = any(
                            tt.sheet == sh.name and tt.c1 <= c <= tt.c2 and tt.r1 <= r <= tt.r2
                            for tt in self.tables
                        )
                    else:
                        hit = name.casefold() in keys
                    if hit:
                        where = f"{sh.name}!{cellname(c, r)}"
                        errors.append(f"{where}: table references have no meaning in PYTHON")
                        break
        return errors

    def convert_table_refs(self) -> tuple[int, int]:
        """Rewrite every formula's table references as the ranges they read now.

        `T[Qty]` becomes `$B$2:$B$4` and `[@Qty]` the relative `B2`, so a fill
        still moves along the rows. A reference to another sheet keeps its
        sheet; one that resolves to an error becomes that error. Returns the
        number of formulas rewritten and how many of them read another sheet.
        """
        from .formula import lexer as lx
        from .formula.evaluator import Reference
        from .formula.parser import _struct_ref

        converted = other_sheet = 0
        for sh in self.sheets:
            for (c, r), cl in sh._cells.items():
                if cl.type != FORMULA or "[" not in cl.text:
                    continue
                try:
                    toks = lx.tokenize(cl.text)
                except FormulaError:
                    continue
                out, last, crosses = [], 0, False
                for t in toks:
                    if t.kind != lx.STRUCT:
                        continue
                    name, inner = t.value
                    try:
                        node = _struct_ref(name, inner, t.pos)
                    except FormulaError:
                        continue
                    ref = self._table_ref(node, sh.name, (c, r))
                    end = t.pos + len(inner) + 2 + (len(name) if name else 0)
                    if isinstance(ref, Reference):
                        dollar = "" if "#this row" in node.areas else "$"
                        a = f"{dollar}{col_name(ref.c1)}{dollar}{ref.r1 + 1}"
                        b = f"{dollar}{col_name(ref.c2)}{dollar}{ref.r2 + 1}"
                        text = a if a == b else f"{a}:{b}"
                        if ref.sheet is not None and ref.sheet != sh.name:
                            text = f"{_quote_sheet(ref.sheet)}!{text}"
                            crosses = True
                    else:
                        text = ref.value
                    out += [cl.text[last : t.pos], text]
                    last = end
                if out:
                    cl.text = "".join(out) + cl.text[last:]
                    converted += 1
                    other_sheet += crosses
        if converted:
            self._dep_graph_built = False
            self.dirty = 1
        return converted, other_sheet

    def _sync_table_headers(self, edited: set[tuple[int, int]]) -> bool:
        """Rename the columns whose header cell was edited, as Excel does.

        A blank header becomes `ColumnN`, a number its text, and a name already
        taken (in any case) takes a suffix on the column further right: `Qty`
        and `qty` become `Qty` and `qty2`. Formulas and names that read a
        renamed column are rewritten. A formula typed into a header is left
        alone. Returns whether any column was renamed."""
        if self.mode == Mode.PYTHON:
            return False  # no table syntax to rewrite: `T[Qty]` is Python there
        renamed = False
        for t in self.tables:
            if t.sheet != self._active.name or not t.header:
                continue
            cols = [c for c, r in edited if r == t.r1 and t.c1 <= c <= t.c2]
            if not cols:
                continue
            want = list(t.columns)
            for c in cols:
                cl = self._cells.get((c, t.r1))
                if cl is not None and cl.type == FORMULA:
                    continue
                text = "" if cl is None else label_value(cl.text) if cl.type == LABEL else cl.text
                want[c - t.c1] = text if text.strip() else ""
            new = _unique_columns(want)
            for k, name in enumerate(new):
                cl = self._cells.get((t.c1 + k, t.r1))
                if cl is not None and cl.type == FORMULA:
                    continue
                shown = "" if cl is None else label_value(cl.text) if cl.type == LABEL else cl.text
                if shown != name or (cl is not None and cl.type != LABEL):
                    self._setcell_no_recalc(t.c1 + k, t.r1, _label_text(name))
            renames = {o.casefold(): n for o, n in zip(t.columns, new, strict=True) if o != n}
            t.columns = new
            if renames:
                self._rewrite_table_columns(t, renames)
                renamed = True
        return renamed

    def _rewrite_table_columns(self, t: Table, renames: dict[str, str]) -> None:
        for sh in self.sheets:
            for (c, r), cl in sh._cells.items():
                if cl.type != FORMULA or "[" not in cl.text:
                    continue
                inside = sh.name == t.sheet and t.c1 <= c <= t.c2 and t.r1 <= r <= t.r2
                text = _rename_table_columns(cl.text, t.name, renames, inside)
                if text is not None:
                    cl.text = text
        for nr in self.names:
            if nr.formula is not None and "[" in nr.formula:
                text = _rename_table_columns(nr.formula, t.name, renames, False)
                if text is not None:
                    nr.formula = text
        # The table parts kept for xlsx save hold calculated-column and totals
        # formulas; Excel fills new rows from them.
        for tt in self.tables:
            if tt.xml is not None and "Formula" in tt.xml:
                rename = functools.partial(
                    _rename_xml_formula, table=t.name, renames=renames, inside=tt is t
                )
                tt.xml = _TABLE_FORMULA_RE.sub(rename, tt.xml)
        self._dep_graph_built = False
        self.dirty = 1

    def _table_ref(self, node: Any, sheet: str | None, cell: tuple[int, int] | None) -> Any:
        """Resolve structured reference ``node`` read from ``cell`` on ``sheet``."""
        from .formula.errors import ExcelError

        if node.table is not None:
            key = node.table.casefold()
            t = next((t for t in self.tables if t.name.casefold() == key), None)
        else:
            home = sheet if sheet is not None else self._active.name
            t = next(
                (
                    t
                    for t in self.tables
                    if cell is not None
                    and t.sheet == home
                    and t.c1 <= cell[0] <= t.c2
                    and t.r1 <= cell[1] <= t.r2
                ),
                None,
            )
        if t is None:
            return ExcelError.REF
        return _table_reference(t, node, cell[1] if cell is not None else None)

    def _name_ast(self, formula: str) -> Any:
        """The parsed AST of a name's formula, or None when it does not parse."""
        key = (formula, self._mode == Mode.HYBRID)
        if key not in self._name_asts:
            try:
                self._name_asts[key] = parse(formula.removeprefix("="), pow_right=key[1])
            except FormulaError:
                self._name_asts[key] = None
        return self._name_asts[key]

    def _dep_named_ranges(self) -> dict[str, Any]:
        """Named ranges keyed lowercase, as `extract_refs` looks them up:
        names are case-insensitive, so `=SUM(sales)` depends on `Sales`."""
        return {k.lower(): v for k, v in self._build_named_ranges().items()}

    def _sheet_cells(self, sheet: str | None) -> dict[tuple[int, int], Cell]:
        """Return the cell store for the named sheet, or active when None.

        Returns an empty dict for unknown sheet names. The value lookups
        check for that first and answer ``#REF!``.
        """
        sh = self._sheet_by_name(sheet)
        return {} if sh is None else sh._cells

    def _cell_is_formula(self, c: int, r: int, sheet: str | None = None) -> bool:
        cl = self._sheet_cells(sheet).get((c, r))
        return cl is not None and cl.type == FORMULA

    def _cell_formula_text(self, c: int, r: int, sheet: str | None = None) -> object:
        """Formula text (leading '=' included) of a formula cell, else None.
        Backs FORMULATEXT."""
        cl = self._sheet_cells(sheet).get((c, r))
        if cl is None or cl.type != FORMULA:
            return None
        return cl.text if cl.text.startswith("=") else f"={cl.text}"

    def _sheet_span(self, first: str, last: str) -> list[str] | None:
        """The sheets from ``first`` to ``last`` in workbook order, either way round."""
        folded = [s.name.casefold() for s in self.sheets]
        try:
            i, j = sorted((folded.index(first.casefold()), folded.index(last.casefold())))
        except ValueError:
            return None
        return [s.name for s in self.sheets[i : j + 1]]

    def stored_in(self, c1: int, r1: int, c2: int, r2: int) -> list[tuple[int, int]]:
        """Positions of the active sheet's stored cells inside the rectangle,
        row by row. Costs the smaller of its area and the sheet's cell count."""
        cells = self._cells
        if (c2 - c1 + 1) * (r2 - r1 + 1) <= len(cells):
            return [(c, r) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1) if (c, r) in cells]
        inside = [(c, r) for c, r in cells if c1 <= c <= c2 and r1 <= r <= r2]
        return sorted(inside, key=lambda p: (p[1], p[0]))

    def stored_bounds(self, c1: int, r1: int, c2: int, r2: int) -> tuple[int, int, int, int] | None:
        """The rectangle cut at its last stored row and column, or None when
        it holds no cell."""
        pts = self.stored_in(c1, r1, c2, r2)
        if not pts:
            return None
        return c1, r1, max(c for c, _ in pts), max(r for _, r in pts)

    def _used_extent(self) -> tuple[int, int]:
        """The largest column and row holding a cell, on any sheet, except
        `_extent_skip`."""
        mc = mr = 0
        for s in [*self.sheets, *self.links.values()]:
            for (c, r), cl in s._cells.items():
                # A styled blank reads as blank, so it does not extend the data.
                if cl.type != EMPTY and (s.name, c, r) != self._extent_skip:
                    mc, mr = max(mc, c), max(mr, r)
        return mc, mr

    def _cell_lookup_value(self, c: int, r: int, sheet: str | None = None) -> object:
        sh = self.sheets[self.active] if sheet is None else self._sheet_by_name(sheet)
        if sh is None:
            from .formula.errors import ExcelError

            return ExcelError.REF
        cl = sh._cells.get((c, r))
        if cl is None or cl.type == EMPTY:
            return None
        # An errored cell reads as its error, not as the NaN standing in for a
        # value it does not have. Returning the NaN dropped the code at the
        # reference boundary: `=1-A1` over a `#NAME?` produced an untyped NaN,
        # which is why `ISERROR` had to test `isnan` and `ERROR.TYPE` could
        # only answer `#N/A`. The evaluator already expects errors from here --
        # `_eval_range` returns one the moment a cell read yields it.
        if cl.err is not None:
            return cl.err
        if cl.type == LABEL:
            return label_value(cl.text)
        if cl.matrix is not None:
            return cl.matrix
        # A bare reference to a spilling anchor reads only its top-left
        # scalar (Excel semantics); the whole array is reached via `A1#`
        # (see `_cell_spill_value`). This is what lets a range that
        # overlaps a spill -- `=SUM(A1:A3)` -- avoid double-counting the
        # anchor's array against the materialised spill cells.
        if cl.sval is not None:
            return cl.val if isinstance(cl.val, bool) else cl.sval
        return cl.val

    def _cell_spill_value(self, c: int, r: int, sheet: str | None = None) -> object:
        """Value of the `A1#` operator: the whole array a formula spilled,
        or the plain scalar for a non-array formula. A cell with no formula
        is #REF!, as in Excel."""
        cl = None
        if sheet is None or self._sheet_by_name(sheet) is not None:
            cl = self._sheet_cells(sheet).get((c, r))
        if cl is None or cl.type != FORMULA:
            from .formula.errors import ExcelError

            return ExcelError.REF
        if cl.err is not None:
            return cl.err
        if cl.arr is not None and cl.arr:
            return Vec(cl.arr, cols=cl.arr_cols)
        if cl.matrix is not None:
            return cl.matrix
        if cl.sval is not None:
            return cl.val if isinstance(cl.val, bool) else cl.sval
        return cl.val

    def _store_formula_result(self, cl: Cell, result: Any) -> None:
        if type(result) is float and not math.isinf(result):
            cl.sval = cl.err = cl.err_msg = cl.matrix = cl.arr = cl.arr_cols = None
            cl.val = result
            return
        from .formula.errors import ExcelError

        result = _as_double(result)
        if isinstance(result, Vec) and not result.data:
            result = ExcelError.CALC
        if isinstance(result, float) and math.isinf(result):
            result = ExcelError.NUM  # e.g. a SUM that overflows; Excel has no infinity
        cl.sval = None
        if isinstance(result, ExcelError):
            cl.arr = None
            cl.arr_cols = None
            cl.matrix = None
            cl.val = float("nan")
            cl.err = result
            cl.err_msg = None
            return
        cl.err = None
        cl.err_msg = None
        if isinstance(result, str):
            cl.matrix = None
            cl.arr = None
            cl.arr_cols = None
            cl.sval = result
            cl.val = 0.0
            return
        if isinstance(result, bool):
            cl.matrix = None
            cl.arr = None
            cl.arr_cols = None
            cl.sval = "TRUE" if result else "FALSE"
            cl.val = result
            return
        if _is_dataframe(result):
            cl.matrix = result
            cl.arr = None
            cl.arr_cols = None
            try:
                cl.val = float(result.iloc[0, 0])
            except (TypeError, ValueError, IndexError):
                cl.val = float("nan")
            return
        if _is_series(result):
            cl.matrix = result.to_frame()
            cl.arr = None
            cl.arr_cols = None
            try:
                cl.val = float(result.iloc[0])
            except (TypeError, ValueError, IndexError):
                cl.val = float("nan")
            return
        if _is_ndarray(result):
            if result.ndim == 0:
                cl.matrix = None
                cl.arr = None
                cl.arr_cols = None
                try:
                    cl.val = float(result)
                except (TypeError, ValueError):
                    cl.val = float("nan")
            else:
                cl.matrix = result
                cl.arr = None
                cl.arr_cols = None
                try:
                    cl.val = float(result.flat[0])
                except (TypeError, ValueError):
                    cl.val = float("nan")
            return
        if isinstance(result, Vec):
            cl.matrix = None
            result, cl.spill_full = _spill_extent(result)
            cl.arr = list(result.data)
            cl.arr_cols = result.cols
            # The anchor's own displayed value is the top-left element; keep
            # `val`/`sval`/`err` consistent with a spill cell's so a string-
            # or bool-first array renders correctly (the array itself stays
            # in `arr`, reachable via `A1#`).
            first = _as_double(result.data[0]) if result.data else float("nan")
            if isinstance(first, ExcelError):
                cl.val = float("nan")
                cl.err = first
            elif isinstance(first, bool):
                cl.val = first
                cl.sval = "TRUE" if first else "FALSE"
            elif isinstance(first, str):
                cl.val = 0.0
                cl.sval = first
            elif isinstance(first, (int, float)):
                cl.val = float(first)
            elif first is None:
                cl.val = 0.0  # a blank element shows 0, as `=A1` over an empty cell
            else:
                cl.val = float("nan")
            return
        cl.matrix = None
        cl.arr = None
        cl.arr_cols = None
        if result is None:
            cl.val = 0.0  # `=A1` over an empty cell is 0, as in Excel
            return
        try:
            cl.val = float(result)
        except (TypeError, ValueError):
            cl.val = float("nan")

    # -- Spill support --

    def _drop_all_spills(self) -> None:
        """Remove every SPILL cell and reset anchors so the next recalc
        rebuilds all spills from scratch. Called before structural edits
        (row/col insert/delete/swap) that relocate cells -- rebuilding is
        both simpler and safer than shifting spill ownership in place."""
        for s in self.sheets:
            for k in [k for k, cl in s._cells.items() if cl.type == SPILL]:
                _drop_spill_cell(s._cells, k)
            for cl in s._cells.values():
                cl.spill_shape = None
        self._spill_blocked.clear()
        self._spill_tails.clear()

    def style_owner(self, c: int, r: int) -> tuple[int, int]:
        """The active-sheet cell holding (c, r)'s style: a spill cell's anchor, else (c, r).

        Spill cells are rebuilt on every recalc of their anchor and are not
        saved, so a style set on one directly would not last.
        """
        return self._spill_anchor_at(c, r) or (c, r)

    def sync_spill_style(self, c: int, r: int) -> None:
        """Copy the style of the anchor at (c, r) onto its current spill cells."""
        anchor = self._cells.get((c, r))
        if anchor is None or anchor.spill_shape is None:
            return
        for sc_pos in self._spill_positions(c, r, anchor.spill_shape):
            sc = self._cells.get(sc_pos)
            if sc is not None and sc.type == SPILL and sc.spill_parent == (c, r):
                own = sc.xstyle
                _copy_style(anchor, sc)
                sc.xstyle = own  # a spilled cell shows its own fill and borders

    def _spill_anchor_at(self, c: int, r: int, sheet: str | None = None) -> tuple[int, int] | None:
        """If (c, r) is a spill cell, return its anchor (c, r); else None."""
        cl = self._sheet_cells(sheet).get((c, r))
        if cl is not None and cl.type == SPILL and cl.spill_parent is not None:
            return cl.spill_parent
        return None

    @staticmethod
    def _spill_positions(ac: int, ar: int, shape: tuple[int, int]) -> Iterator[tuple[int, int]]:
        """Non-anchor (c, r) positions of a spill rectangle."""
        rows, cols = shape
        for dr in range(rows):
            for dc in range(cols):
                if dr == 0 and dc == 0:
                    continue
                yield ac + dc, ar + dr

    def _clear_spill(
        self, sheet: str | None, ac: int, ar: int, anchor_cl: Cell
    ) -> set[tuple[str | None, int, int]]:
        """Remove the SPILL cells owned by the anchor at (ac, ar). Returns
        the workbook keys whose value was cleared."""
        changed: set[tuple[str | None, int, int]] = set()
        self._spill_tails.pop((sheet, ac, ar), None)
        if anchor_cl.spill_shape is None:
            return changed
        cells = self._sheet_cells(sheet)
        for c, r in self._spill_positions(ac, ar, anchor_cl.spill_shape):
            sc = cells.get((c, r))
            if sc is not None and sc.type == SPILL and sc.spill_parent == (ac, ar):
                _drop_spill_cell(cells, (c, r))
                self._clear_deps((sheet, c, r))
                changed.add((sheet, c, r))
        anchor_cl.spill_shape = None
        return changed

    def _store_scalar_into(self, sc: Cell, val: Any) -> None:
        """Write one spilled element into a SPILL cell's value fields."""
        from .formula.errors import ExcelError

        sc.arr = None
        sc.arr_cols = None
        sc.matrix = None
        sc.sval = None
        sc.err = None
        sc.err_msg = None
        val = _as_double(val)
        if isinstance(val, float) and math.isinf(val):
            val = ExcelError.NUM
        if isinstance(val, ExcelError):
            sc.val = float("nan")
            sc.err = val
        elif isinstance(val, bool):
            sc.val = val
            sc.sval = "TRUE" if val else "FALSE"
        elif isinstance(val, str):
            sc.val = 0.0
            sc.sval = val
        elif isinstance(val, (int, float)):
            sc.val = float(val)
        elif val is None:
            sc.val = 0.0
        else:
            try:
                sc.val = float(val)
            except (TypeError, ValueError):
                sc.val = float("nan")

    def _set_spill_error(self, cl: Cell) -> None:
        from .formula.errors import ExcelError

        cl.arr = None
        cl.arr_cols = None
        cl.matrix = None
        cl.sval = None
        cl.val = float("nan")
        cl.err = ExcelError.SPILL
        cl.err_msg = None
        cl.spill_shape = None

    def _tails_over(
        self, sheet: str | None, c: int, r: int, rows: int = 1, cols: int = 1
    ) -> list[tuple[int, int]]:
        """The anchors on ``sheet`` whose whole-column spill overlaps the
        ``rows`` x ``cols`` rectangle at (c, r), the anchor cell excluded."""
        return [
            (oc, orow)
            for (s, oc, orow), (orows, ocols) in self._spill_tails.items()
            if s == sheet
            and c < oc + ocols
            and oc < c + cols
            and r < orow + orows
            and orow < r + rows
            and (rows, cols, c, r) != (1, 1, oc, orow)
        ]

    @staticmethod
    def _spill_tail_blocked(
        cells: dict[tuple[int, int], Cell],
        ac: int,
        ar: int,
        full: tuple[int, int],
        used: tuple[int, int],
        extent: tuple[int, int] | None,
    ) -> bool:
        """Whether a spill of shape ``full`` at (ac, ar) runs off the sheet or
        covers a cell outside its ``used`` (rows, cols) that is not empty or its own."""
        rows, cols = full
        if ac + cols > NCOL or ar + rows > NROW:
            return True
        # Past the used extent every cell is blank, so usually nothing is left.
        last_r = ar + rows - 1 if extent is None else min(ar + rows - 1, extent[1])
        last_c = ac + cols - 1 if extent is None else min(ac + cols - 1, extent[0])
        used_r, used_c = ar + used[0], ac + used[1]

        def blocks(cl: Cell | None) -> bool:
            return (
                cl is not None
                and cl.type != EMPTY
                and not (cl.type == SPILL and cl.spill_parent == (ac, ar))
            )

        def any_in(r1: int, r2: int, c1: int, c2: int) -> bool:
            if r1 > r2 or c1 > c2:
                return False
            if (r2 - r1 + 1) * (c2 - c1 + 1) <= len(cells):
                return any(
                    blocks(cells.get((c, r))) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)
                )
            return any(
                c1 <= c <= c2 and r1 <= r <= r2 and blocks(cl) for (c, r), cl in cells.items()
            )

        # The columns right of the used ones, then the rows below them.
        return any_in(ar, min(used_r - 1, last_r), used_c, last_c) or any_in(
            used_r, last_r, ac, last_c
        )

    def _apply_spill(
        self,
        sheet: str | None,
        ac: int,
        ar: int,
        anchor_cl: Cell,
        extent: tuple[int, int] | None = None,
    ) -> set[tuple[str | None, int, int]]:
        """Materialise (or tear down) the spill for the anchor at (ac, ar).

        Returns the set of workbook keys whose value changed -- spill cells
        created, removed, or updated -- so the caller can recompute their
        consumers in a follow-up pass.
        """
        key = (sheet, ac, ar)
        self._spill_blocked.discard(key)
        self._spill_tails.pop(key, None)
        if not anchor_cl.arr and anchor_cl.spill_shape is None:
            return set()
        changed: set[tuple[str | None, int, int]] = set()
        arr = anchor_cl.arr
        cols = anchor_cl.arr_cols if anchor_cl.arr_cols else 1
        cells = self._sheet_cells(sheet)
        # `spill_full` is stale once the formula stops returning an array.
        full = anchor_cl.spill_full if anchor_cl.type == FORMULA and arr else None
        used = (len(arr) // cols if arr else 0, cols)
        if full is not None and self._spill_tail_blocked(cells, ac, ar, full, used, extent):
            changed |= self._clear_spill(sheet, ac, ar, anchor_cl)
            self._set_spill_error(anchor_cl)
            self._spill_blocked.add(key)
            return changed
        # No array, or a single element: not a spill. Tear down any prior.
        rows = len(arr) // cols if arr else 0
        if anchor_cl.type != FORMULA or not arr or len(arr) <= 1 or rows * cols <= 1:
            changed = self._clear_spill(sheet, ac, ar, anchor_cl)
            if full is not None:  # one used row: the column is still reserved
                self._spill_tails[key] = full
            return changed
        new_shape = (rows, cols)
        old_positions = (
            set(self._spill_positions(ac, ar, anchor_cl.spill_shape))
            if anchor_cl.spill_shape is not None
            else set()
        )
        # Off-sheet, or blocked by a foreign non-empty cell -> #SPILL!.
        if ac + cols > NCOL or ar + rows > NROW:
            changed |= self._clear_spill(sheet, ac, ar, anchor_cl)
            self._set_spill_error(anchor_cl)
            self._spill_blocked.add((sheet, ac, ar))
            return changed
        for c, r in self._spill_positions(ac, ar, new_shape):
            other = cells.get((c, r))
            if other is None or other.type == EMPTY:
                continue
            if other.type == SPILL and other.spill_parent == (ac, ar):
                continue
            changed |= self._clear_spill(sheet, ac, ar, anchor_cl)
            self._set_spill_error(anchor_cl)
            self._spill_blocked.add((sheet, ac, ar))
            return changed
        # Materialise each non-anchor element (arr is row-major).
        new_positions: set[tuple[int, int]] = set()
        for dr in range(rows):
            for dc in range(cols):
                if dr == 0 and dc == 0:
                    continue
                c, r = ac + dc, ar + dr
                sc = cells.get((c, r))
                if sc is None:
                    sc = Cell()
                    cells[(c, r)] = sc
                prev = (sc.type, sc.val, sc.sval, sc.err)
                own = sc.xstyle
                sc.clear()
                sc.type = SPILL
                sc.spill_parent = (ac, ar)
                _copy_style(anchor_cl, sc)
                sc.xstyle = own  # a spilled cell shows its own fill and borders
                self._store_scalar_into(sc, arr[dr * cols + dc])
                new_positions.add((c, r))
                self._clear_deps((sheet, c, r))
                self._register_deps((sheet, c, r), {(sheet, ac, ar)}, False)
                if (sc.type, sc.val, sc.sval, sc.err) != prev:
                    changed.add((sheet, c, r))
        # Remove cells that were in the old rectangle but not the new one.
        for c, r in old_positions - new_positions:
            sc = cells.get((c, r))
            if sc is not None and sc.type == SPILL and sc.spill_parent == (ac, ar):
                _drop_spill_cell(cells, (c, r))
                self._clear_deps((sheet, c, r))
                changed.add((sheet, c, r))
        anchor_cl.spill_shape = new_shape
        if full is not None:
            self._spill_tails[key] = full
        # A whole-column spill this one now runs into re-checks next pass,
        # when the used extent includes these cells.
        overrun = self._tails_over(sheet, ac, ar, rows, cols)
        changed |= {(sheet, oc, orow) for oc, orow in overrun if (oc, orow) != (ac, ar)}
        return changed

    def _new_env(self) -> Any:
        """An evaluation environment over the current workbook."""
        from .formula import Env

        return Env(
            cell_value=self._cell_lookup_value,
            sheet_span=self._sheet_span,
            used_extent=self._used_extent,
            sheet_names=lambda: [s.name for s in self.sheets],
            builtins=self._eval_globals,
            named_ranges=self._build_named_ranges(),
            py_registry=self._build_py_registry(),
            cell_is_formula=self._cell_is_formula,
            cell_spill_value=self._cell_spill_value,
            cell_formula_text=self._cell_formula_text,
            table_ref=self._table_ref,
            stored_cells=self._stored_cells,
            hidden_rows=self._hidden_rows,
        )

    def _hidden_rows(self, sheet: str | None) -> tuple[set[int], set[int]]:
        """``sheet``'s hidden rows and the subset a filter hid."""
        sh = self._sheet_by_name(sheet)
        return (set(), set()) if sh is None else (sh.hidden_rows, sh.filtered_rows)

    def _stored_cells(self, sheet: str | None) -> dict[tuple[int, int], Cell] | None:
        """The live cell store of ``sheet`` (active for None), or None if unknown."""
        sh = self._sheet_by_name(sheet)
        return None if sh is None else sh._cells

    def evaluate(self, formula: str, sheet: str | None = None) -> Any:
        """The value of ``formula`` read on ``sheet`` (default: active), writing no cell.

        For EXCEL and HYBRID mode. A relative reference reads as from A1. Returns
        a scalar, a ``Vec`` or an ``ExcelError``; text that does not parse is ``#NAME?``.
        """
        from .formula import evaluate, parse
        from .formula.errors import ExcelError, FormulaError
        from .formula.evaluator import TimeLimit

        try:
            node = parse(formula.removeprefix("="), pow_right=self._mode == Mode.HYBRID)
        except FormulaError:
            return ExcelError.NAME
        active = self.active
        try:
            if sheet is not None:
                self.set_active(sheet)
            env = self._new_env()
            env.current_sheet = self._active.name
            env.current_cell = (0, 0)
            env.deadline = time.monotonic() + RECALC_TIME_LIMIT
            return evaluate(node, env)
        except TimeLimit:
            return ExcelError.CALC
        except RecursionError:
            return ExcelError.NUM
        finally:
            self.active = active

    def _recalc_topo(
        self, dirty3: set[tuple[str | None, int, int]] | None, deadline: float | None = None
    ) -> set[tuple[str | None, int, int]]:
        """Topological recalc: evaluate only the closure of dirty cells.

        Multi-sheet aware: dep keys are ``(sheet, c, r)`` workbook-wide;
        the closure spans every sheet that has formulas reading the
        dirty cells.

        ``dirty3`` is a set of workbook ``(sheet, c, r)`` keys, or ``None``
        for a full recompute across all sheets. Returns the set of spill
        positions whose value changed this pass, so ``recalc`` can drive a
        follow-up pass over their consumers.
        """
        from .formula import evaluate, parse
        from .formula.errors import ExcelError, FormulaError, explain, take_reason
        from .formula.evaluator import TimeLimit
        from .formula.evaluator import _cse_result as cse_result
        from .formula.evaluator import _legacy_result as legacy_result

        env = self._new_env()
        env.deadline = deadline

        pow_right = self._mode == Mode.HYBRID
        spill_changed: set[tuple[str | None, int, int]] = set()

        # Build the closure: BFS over `_subscribers` from the dirty set and
        # the volatile cells, so a volatile cell's consumers recompute too.
        # If dirty is None, the closure is every formula cell across every
        # sheet, and the graph is rebuilt: callers such as undo and sort
        # write cells directly and rely on a full recalc to catch up.
        cache_key = None
        closure: set[DepKey]
        order: list[DepKey]
        if dirty3 is not None:
            # A formula without references adds no edge but joins the closure.
            formulas = frozenset(
                k for k in dirty3 if (fc := self._cell_at(k)) is not None and fc.type == FORMULA
            )
            cache_key = (frozenset(dirty3), formulas)
        cached = self._topo_cache.get(cache_key) if cache_key is not None else None
        if cached is not None:
            closure, order, stuck = cached
        elif dirty3 is None:
            self._rebuild_dep_graph()
            for s in self.sheets:
                s._circular = set()  # rebuilt below; a moved cell's old entry must go
            # Range nodes too: Kahn orders only by in-closure edges.
            closure = set(self._ranges)
            for s in self.sheets:
                for (c, r), cl in s._cells.items():
                    if cl.type == FORMULA:
                        closure.add((s.name, c, r))
        else:
            closure = {*self._volatile, *formulas}
            stack: list[DepKey] = list(dirty3 | self._volatile)
            while stack:
                node = stack.pop()
                subs: list[DepKey] = list(self._subscribers.get(node, ()))
                if not isinstance(node, RangeKey):
                    subs += self._ranges.containing(*node)
                for sub in subs:
                    if sub not in closure:
                        closure.add(sub)
                        stack.append(sub)

        if cached is None:
            # Topological order via Kahn's algorithm. In-edges restricted to
            # cells inside the closure -- deps outside the closure are already
            # up to date and don't gate evaluation order.
            in_count: dict[DepKey, int] = {}
            children: dict[DepKey, list[DepKey]] = {}
            for k in closure:
                deps = self._dep_of.get(k, set())
                in_closure = deps & closure
                in_count[k] = in_count.get(k, 0) + len(in_closure)
                for d in in_closure:
                    children.setdefault(d, []).append(k)
                if not isinstance(k, RangeKey):
                    # A range's in-edges: the closure cells it contains.
                    for rk in self._ranges.containing(*k):
                        if rk in closure:
                            in_count[rk] = in_count.get(rk, 0) + 1
                            children.setdefault(k, []).append(rk)

            ready = [k for k, n in in_count.items() if n == 0]
            order = []
            while ready:
                k = ready.pop()
                order.append(k)
                for child in children.get(k, ()):
                    in_count[child] -= 1
                    if in_count[child] == 0:
                        ready.append(child)
            # Kahn leaves out each cycle and everything that reads one.
            stuck = {k for k in closure.difference(order) if not isinstance(k, RangeKey)}
            if cache_key is not None:
                if len(self._topo_cache) >= 8:
                    self._topo_cache.clear()
                self._topo_cache[cache_key] = (closure, order, stuck)

        # Evaluate in dependency order. Switch the active sheet for
        # each formula so `current_cell` and the active-sheet cell
        # callback resolve in the right scope -- but capture+restore
        # so user-visible `g.active` doesn't change.
        saved_active = self.active
        # Per sheet name: its cell store and index, resolved once per pass.
        sheet_info: dict[str, tuple[dict[tuple[int, int], Cell], int | None]] = {}
        # A volatile formula reads cells the graph cannot see (`INDIRECT`,
        # `OFFSET`), so they may not have run yet. Such a read runs them
        # first; a read of one still running is a cycle.
        pending: set[DepKey] = {k for k in order if not isinstance(k, RangeKey)}
        running: list[tuple[str | None, int, int]] = []
        # How many of `running` are volatile. While any is, every read is
        # checked: a cell run early for one reads its own inputs early too.
        volatile_running = 0

        def run(key: tuple[str | None, int, int]) -> None:
            nonlocal spill_changed
            pending.discard(key)
            sheet_name, c, r = key
            if sheet_name is None:
                cells, sheet_idx = self._cells, None
            else:
                info = sheet_info.get(sheet_name)
                if info is None:
                    names = [s.name for s in self.sheets]
                    info = sheet_info[sheet_name] = (
                        self._sheet_cells(sheet_name),
                        names.index(sheet_name) if sheet_name in names else None,
                    )
                cells, sheet_idx = info
            fcl = cells.get((c, r))
            if fcl is None or fcl.type != FORMULA:
                return
            text = fcl.text[1:] if fcl.text.startswith("=") else fcl.text
            if fcl.ast is None or fcl.ast_text != text:
                fcl.ast_text = text
                try:
                    fcl.ast = parse(text, pow_right=pow_right)
                except FormulaError:
                    fcl.ast = None
            # A link the file's cache cannot answer keeps Excel's value.
            if fcl.cached is not None:
                self._store_formula_result(fcl, fcl.cached)
                fcl.err_msg = "links to another workbook: the value Excel saved"
                return
            if fcl.ast is None:
                # Unparseable, e.g. a table reference `T[Col]`: an error
                # value, so references to it propagate one, not a NaN.
                self._store_formula_result(fcl, ExcelError.NAME)
                try:
                    parse(text, pow_right=pow_right)
                except FormulaError as exc:
                    fcl.err_msg = f"syntax error: {exc}"
                return
            # Make this formula's home sheet active during eval so
            # unsheeted refs in the formula resolve to its own
            # sheet via the Env callback.
            if sheet_idx is not None:
                self.active = sheet_idx
            env.current_cell = (c, r)
            env.current_sheet = sheet_name
            env.legacy, env.array_depth = fcl.legacy, 0
            take_reason()
            nonlocal volatile_running
            running.append(key)
            vol = key in self._volatile
            if vol and not volatile_running:
                env.cell_value, env.cell_spill_value = lookup, spill_lookup
            volatile_running += vol
            stopped = False
            try:
                if deadline is not None and time.monotonic() > deadline:
                    raise TimeLimit
                result = evaluate(fcl.ast, env)
                if fcl.legacy:
                    result = legacy_result(result, env)
                elif fcl.cse is not None:
                    result = cse_result(result, env, *fcl.cse)
            except TimeLimit:
                stopped = True
                result = explain(
                    ExcelError.CALC, f"calculation stopped after {RECALC_TIME_LIMIT:g} s"
                )
            except RecursionError:
                result = explain(ExcelError.NUM, "nested or recursive too deeply")
            except Exception:
                result = float("nan")
            finally:
                running.pop()
                volatile_running -= vol
                if vol and not volatile_running:
                    env.cell_value = self._cell_lookup_value
                    env.cell_spill_value = self._cell_spill_value
            self._store_formula_result(fcl, result)
            reason = take_reason()
            # An error the formula caught leaves a stale reason; match it.
            if reason is not None and fcl.err is reason[0]:
                fcl.err_msg = reason[1]
            spill_changed |= self._apply_spill(sheet_name, c, r, fcl, env.extent())
            if stopped and running:
                raise TimeLimit  # stop the formula that asked for this one too

        def demand(c: int, r: int, sheet: str | None) -> bool:
            """Run a pending cell a volatile formula reads. False on a cycle."""
            if not volatile_running:
                return True
            k = (self._canon_sheet(sheet) if sheet is not None else self._active.name, c, r)
            cl = self._cell_at(k)
            if cl is not None and cl.type == SPILL and cl.spill_parent is not None:
                k = (k[0], *cl.spill_parent)
            if k in running:
                return self.iterate is not None  # iterating: read its last value
            if k in pending:
                outer = (
                    self.active,
                    env.current_cell,
                    env.current_sheet,
                    env.legacy,
                    env.array_depth,
                    take_reason(),
                )
                run(k)
                self.active, env.current_cell, env.current_sheet = outer[:3]
                env.legacy, env.array_depth = outer[3], outer[4]
                if outer[5] is not None:
                    explain(*outer[5])
            return True

        def lookup(c: int, r: int, sheet: str | None = None) -> object:
            return self._cell_lookup_value(c, r, sheet) if demand(c, r, sheet) else ExcelError.CIRC

        def spill_lookup(c: int, r: int, sheet: str | None = None) -> object:
            return self._cell_spill_value(c, r, sheet) if demand(c, r, sheet) else ExcelError.CIRC

        # `demand` does nothing while no volatile formula runs; skip it then.
        env.cell_value = self._cell_lookup_value
        env.cell_spill_value = self._cell_spill_value
        try:
            for key in order:
                if key in pending and not isinstance(key, RangeKey):
                    run(key)
            if stuck and self.iterate is not None:
                self._iterate_cycles(stuck, self.iterate, run, env, deadline)
        finally:
            self.active = saved_active

        # Anything left in the closure but not in `order` is in a cycle.
        # Cells that were in the closure get their `_circular` membership
        # rewritten from scratch; cells outside the closure are left alone.
        closure_cells: set[tuple[str | None, int, int]] = {
            k for k in closure if not isinstance(k, RangeKey)
        }
        # Excel sweeps a cycle on every recalc, not only when its inputs change.
        self._cycle_cells = (self._cycle_cells - closure_cells) | stuck
        unresolved = set() if self.iterate is not None else stuck
        # Update each affected sheet's `_circular` set (per-sheet 2-tuples).
        affected_sheets: set[str | None] = {s for (s, _c, _r) in closure_cells}
        for s_name in affected_sheets:
            sh: Sheet | None = self._sheet_by_name(s_name) if s_name is not None else self._active
            if sh is None:
                continue
            # Drop closure cells from this sheet's circular set.
            if sh._circular:
                sh._circular -= {(c, r) for (sn, c, r) in closure_cells if sn == s_name}
                if dirty3 is not None:
                    sh._circular -= {(c, r) for (sn, c, r) in dirty3 if sn == s_name}
            if unresolved:
                sh._circular |= {(c, r) for (sn, c, r) in unresolved if sn == s_name}
        if unresolved:
            from .formula.errors import ExcelError as _XE

            for key in unresolved:
                circ_cl: Cell | None = self._cell_at(key)
                if circ_cl is not None:
                    if circ_cl.spill_shape is not None:
                        spill_changed |= self._clear_spill(key[0], key[1], key[2], circ_cl)
                    circ_cl.arr = None
                    circ_cl.matrix = None
                    circ_cl.val = float("nan")
                    circ_cl.err = _XE.CIRC
                    circ_cl.err_msg = None

        return spill_changed

    def _iterate_cycles(
        self,
        stuck: set[tuple[str | None, int, int]],
        iterate: tuple[int, float],
        run: Callable[[tuple[str | None, int, int]], None],
        env: Any,
        deadline: float | None,
    ) -> None:
        """Evaluate the cells in or downstream of a cycle as Excel's iteration does.

        Each sweep runs every such cell once, in sheet, row, column order, each
        reading the latest value of the others. Sweeps stop when no cell moved
        by ``iterate[1]``, or after ``iterate[0]``. A cell starts from its
        current value; one with none, or ``#CIRC!``, starts from 0. Measured in
        Excel 16.114: `docs/dev/iteration.md`.
        """
        from .formula.errors import ExcelError

        count, delta = iterate
        pos: dict[str | None, int] = {s.name: i for i, s in enumerate(self.sheets)}
        order = sorted(stuck, key=lambda k: (pos.get(k[0], -1), k[2], k[1]))
        cells = [self._cell_at(k) for k in order]
        for cl in cells:
            if cl is not None and (cl.err is ExcelError.CIRC or cl.val != cl.val):
                self._store_formula_result(cl, 0.0)
        for _ in range(count):
            change = 0.0
            for k, cl in zip(order, cells, strict=True):
                before = _iter_state(cl)
                env.clear_range_cache()
                run(k)
                change = max(change, _iter_change(before, _iter_state(cl)))
            if change < delta or (deadline is not None and time.monotonic() > deadline):
                break

    def _cell_at(self, key: tuple[str | None, int, int]) -> Cell | None:
        """Resolve a workbook-level dep key to its Cell, if any."""
        sheet, c, r = key
        return self._sheet_cells(sheet).get((c, r))

    def _canon_sheet(self, name: str | None) -> str | None:
        sh = None if name is None else self._sheet_by_name(name)
        return name if sh is None else sh.name

    def _sheet_by_name(self, name: str | None) -> Sheet | None:
        """The sheet called ``name`` ignoring case, as Excel matches; active for None."""
        if name is None:
            return self._active
        for s in self.sheets:  # most references spell the name exactly
            if s.name == name:
                return s
        key = name.casefold()
        for s in self.sheets:
            if s.name.casefold() == key:
                return s
        return self.links.get(key)

    def _rewrite_all_sheets(self, move: _RefMove) -> None:
        """Apply ``move`` to every reference in the workbook that resolves
        against the active sheet -- the one a structural edit acts on.

        Every sheet's formulas are scanned, not just the active sheet's: a
        formula on another sheet that names this one (`Sheet1!A2`) has to
        follow the edit, and one on the active sheet that names another
        (`Data!A2`) must not. Scanning only the active sheet got both wrong,
        rewriting the cross-sheet references it should have left alone and
        missing the ones it should have moved.
        """
        edited = self._active.name
        for sheet in self.sheets:
            for cl in sheet._cells.values():
                if cl.type != FORMULA:
                    continue
                new = _rewrite_refs_on_sheet(
                    cl.text, sheet.name, edited, move, self.mode != Mode.PYTHON
                )
                if new is not None:
                    cl.text = new
        for nr in self.names:
            if nr.formula is not None:
                # A bare reference in a name has no home sheet, so only a
                # qualified one moves.
                new = _rewrite_refs_on_sheet(nr.formula, "", edited, move, True)
                if new is not None:
                    nr.formula = new

    def _fixrefs(self, axis: str, a: int, b: int) -> None:
        def swap(v: int) -> int:
            return b if v == a else a if v == b else v

        def move(a: RefMatch, b: RefMatch) -> tuple[int, int, int, int]:
            c1, r1, c2, r2 = a.col, a.row, b.col, b.row
            if axis == "R":
                return c1, swap(r1), c2, swap(r2)
            return swap(c1), r1, swap(c2), r2

        self._rewrite_all_sheets(move)

    def _shiftrefs(self, axis: str, pos: int, direction: int) -> None:
        def move(a: RefMatch, b: RefMatch) -> tuple[int, int, int, int] | None:
            c1, r1, c2, r2 = a.col, a.row, b.col, b.row
            a1, a2 = (r1, r2) if axis == "R" else (c1, c2)
            if direction > 0:
                n1 = a1 + 1 if a1 >= pos else a1
                n2 = a2 + 1 if a2 >= pos else a2
            elif a1 == pos and a2 == pos:
                return None  # Excel: #REF!
            else:
                # A deleted range corner lands on the surviving line next to it
                # on the range's side, so the range shrinks.
                n1 = a1 - 1 if a1 > pos or (a1 == pos and a2 < pos) else a1
                n2 = a2 - 1 if a2 > pos or (a2 == pos and a1 < pos) else a2
            return (c1, n1, c2, n2) if axis == "R" else (n1, r1, n2, r2)

        self._rewrite_all_sheets(move)

    def _shift_names(self, axis: str, pos: int, direction: int) -> None:
        """Move named-range coordinates across an insert/delete.

        The sibling of `_shiftrefs`: that rewrites references written in cell
        text, this moves the rectangles held in `self.names`. Without it a name
        keeps pointing at the coordinates it had before the edit, so it reads
        the wrong cells and reports no error at all -- silently wrong answers,
        the worst failure mode available.

        Rules match a spreadsheet's: a line inserted *above* a range moves the
        whole range down; one inserted *inside* it grows the range; deletes
        mirror both. A delete that consumes every line of a range leaves
        nothing to point at, so the name is dropped -- a formula using it then
        fails as an unknown name, which is visible, rather than resolving to a
        rectangle that no longer means anything. (Excel shows `#REF!` here; the
        distinction is the error text, not the outcome.)

        Only names resolving against the edited sheet move: sheet-qualified
        ones bound elsewhere are untouched, and a sheet-agnostic name follows
        the active sheet because that is where it resolves.
        """
        active = self._active.name
        limit = NROW if axis == "R" else NCOL
        kept: list[NamedRange] = []
        for nr in self.names:
            if nr.formula is not None or (nr.sheet is not None and nr.sheet != active):
                kept.append(nr)  # a formula's references move in `_rewrite_all_sheets`
                continue
            lo, hi = (nr.r1, nr.r2) if axis == "R" else (nr.c1, nr.c2)
            if direction > 0:
                if pos <= lo:
                    lo += 1
                    hi += 1
                elif pos <= hi:
                    hi += 1
                lo = min(lo, limit - 1)
                hi = min(hi, limit - 1)
            else:
                if pos < lo:
                    lo -= 1
                    hi -= 1
                elif pos <= hi:
                    hi -= 1
                if hi < lo:
                    continue  # the range lost every line it covered
            if axis == "R":
                nr.r1, nr.r2 = lo, hi
            else:
                nr.c1, nr.c2 = lo, hi
            kept.append(nr)
        self.names = kept

    def _shift_tables(self, axis: str, pos: int, direction: int) -> None:
        """Move the active sheet's tables across an insert/delete, as
        `_shift_names` moves names. A table that loses its header row, or
        every data row, is dropped: its references then give #REF!."""
        kept: list[Table] = []
        for t in self.tables:
            if t.sheet != self._active.name:
                kept.append(t)
                continue
            lo, hi = (t.r1, t.r2) if axis == "R" else (t.c1, t.c2)
            if direction > 0:
                if pos <= lo:
                    lo, hi = lo + 1, hi + 1
                elif pos <= hi:
                    hi += 1
                    if axis == "C":
                        taken = {c.casefold() for c in t.columns}
                        k = 1
                        while f"column{k}" in taken:
                            k += 1
                        t.columns.insert(pos - t.c1, f"Column{k}")
                if hi >= (NROW if axis == "R" else NCOL):
                    continue  # pushed off the grid
            else:
                if pos < lo:
                    lo, hi = lo - 1, hi - 1
                elif pos <= hi:
                    if axis == "R" and t.header and pos == t.r1:
                        continue
                    if axis == "R" and t.totals and pos == t.r2:
                        t.totals = 0
                    if axis == "C":
                        del t.columns[pos - t.c1]
                    hi -= 1
                if hi < lo or (axis == "R" and hi - lo + 1 <= t.header + t.totals):
                    continue
            if axis == "R":
                t.r1, t.r2 = lo, hi
            else:
                t.c1, t.c2 = lo, hi
            kept.append(t)
        self.tables = kept

    def _shift_layout(self, axis: str, pos: int, direction: int) -> None:
        """Move merged ranges, and row heights, across an insert/delete.

        As Excel: an insert inside a merge widens it, and a delete inside one
        narrows it. A merge left one cell is no merge.
        """
        sh = self._active
        merges: list[tuple[int, int, int, int]] = []
        for c1, r1, c2, r2 in sh.merges:
            lo, hi = (r1, r2) if axis == "R" else (c1, c2)
            if direction > 0:
                lo, hi = lo + (lo >= pos), hi + (hi >= pos)
            else:
                if lo == hi == pos:
                    continue
                lo, hi = lo - (lo > pos), hi - (hi >= pos)
            m = (c1, lo, c2, hi) if axis == "R" else (lo, r1, hi, r2)
            if (m[0], m[1]) != (m[2], m[3]):
                merges.append(m)
        sh.merges = merges
        if axis == "R" and sh.heights:
            moved: dict[int, float] = {}
            for r, h in sh.heights.items():
                if direction < 0 and r == pos:
                    continue
                nr = r + direction if r >= pos else r
                if 0 <= nr < NROW:
                    moved[nr] = h
            sh.heights = moved
        if axis == "R":
            for name in ("hidden_rows", "filtered_rows"):
                rows: set[int] = getattr(sh, name)
                if rows:
                    shifted = {
                        r + direction if r >= pos else r for r in rows if r != pos or direction > 0
                    }
                    setattr(sh, name, {r for r in shifted if 0 <= r < NROW})
        if sh.autofilter is not None:
            sh.autofilter = _shift_autofilter(sh.autofilter, axis, pos, direction)

    def _shift_widths(self, pos: int, direction: int) -> None:
        """Move per-column widths across a column insert/delete.

        A width belongs to the column it was dragged on, so it has to travel
        with that column -- otherwise inserting a column leaves every width to
        the right attached to its neighbour. A deleted column's width goes with
        it.
        """
        widths = self._active.widths
        if not widths:
            return
        shifted: dict[int, int] = {}
        for c, w in widths.items():
            if direction < 0 and c == pos:
                continue  # the column itself is gone
            nc = c + direction if c >= pos else c
            if 0 <= nc < NCOL:
                shifted[nc] = w
        self._active.widths = shifted

    def can_insert(self, axis: str, at: int, count: int = 1) -> bool:
        """True when inserting ``count`` lines at ``at`` would lose no data.

        The sheet is a fixed NROW x NCOL grid, so an insert near the end pushes
        the last lines past the edge. Silently dropping them is data loss the
        user never asked for and cannot see, so callers check first and refuse.
        ``axis`` is "R" for rows or "C" for columns.
        """
        limit = NROW if axis == "R" else NCOL
        edge = limit - count  # a line at or past this is pushed off the end
        for (c, r), cl in self._cells.items():
            if cl.type == EMPTY:
                continue
            pos = r if axis == "R" else c
            if pos >= at and pos >= edge:
                return False
        return True

    def insertrow(self, at: int) -> bool:
        """Insert one row at ``at``. False, without mutating, if that would push
        a populated row off the bottom of the sheet."""
        if not self.can_insert("R", at):
            return False
        self._drop_all_spills()
        new_cells: dict[tuple[int, int], Cell] = {}
        for (c, r), cl in self._cells.items():
            if r >= at:
                new_cells[(c, r + 1)] = cl
            else:
                new_cells[(c, r)] = cl
        self._cells = new_cells
        self._shiftrefs("R", at, +1)
        self._shift_names("R", at, +1)
        self._shift_tables("R", at, +1)
        self._shift_layout("R", at, +1)
        self._rebuild_dep_graph()
        self.dirty = 1
        return True

    def insertcol(self, at: int) -> bool:
        """Insert one column at ``at``. False, without mutating, if that would
        push a populated column off the right edge of the sheet."""
        if not self.can_insert("C", at):
            return False
        self._drop_all_spills()
        new_cells: dict[tuple[int, int], Cell] = {}
        for (c, r), cl in self._cells.items():
            if c >= at:
                new_cells[(c + 1, r)] = cl
            else:
                new_cells[(c, r)] = cl
        self._cells = new_cells
        self._shiftrefs("C", at, +1)
        self._shift_names("C", at, +1)
        self._shift_tables("C", at, +1)
        self._shift_layout("C", at, +1)
        self._shift_widths(at, +1)
        self._rebuild_dep_graph()
        self.dirty = 1
        return True

    def deleterow(self, at: int) -> None:
        self._drop_all_spills()
        self._shiftrefs("R", at, -1)
        self._shift_names("R", at, -1)
        self._shift_tables("R", at, -1)
        self._shift_layout("R", at, -1)
        new_cells: dict[tuple[int, int], Cell] = {}
        for (c, r), cl in self._cells.items():
            if r == at:
                continue
            elif r > at:
                new_cells[(c, r - 1)] = cl
            else:
                new_cells[(c, r)] = cl
        self._cells = new_cells
        self._rebuild_dep_graph()
        self.dirty = 1

    def deletecol(self, at: int) -> None:
        self._drop_all_spills()
        self._shiftrefs("C", at, -1)
        self._shift_names("C", at, -1)
        self._shift_tables("C", at, -1)
        self._shift_layout("C", at, -1)
        self._shift_widths(at, -1)
        new_cells: dict[tuple[int, int], Cell] = {}
        for (c, r), cl in self._cells.items():
            if c == at:
                continue
            elif c > at:
                new_cells[(c - 1, r)] = cl
            else:
                new_cells[(c, r)] = cl
        self._cells = new_cells
        self._rebuild_dep_graph()
        self.dirty = 1

    def swaprow(self, a: int, b: int) -> None:
        self._drop_all_spills()
        new_cells: dict[tuple[int, int], Cell] = {}
        for (c, r), cl in self._cells.items():
            if r == a:
                new_cells[(c, b)] = cl
            elif r == b:
                new_cells[(c, a)] = cl
            else:
                new_cells[(c, r)] = cl
        self._cells = new_cells
        h = self._active.heights
        ha, hb = h.pop(a, None), h.pop(b, None)
        if ha is not None:
            h[b] = ha
        if hb is not None:
            h[a] = hb
        self._fixrefs("R", a, b)
        self._rebuild_dep_graph()

    def swapcol(self, a: int, b: int) -> None:
        self._drop_all_spills()
        new_cells: dict[tuple[int, int], Cell] = {}
        for (c, r), cl in self._cells.items():
            if c == a:
                new_cells[(b, r)] = cl
            elif c == b:
                new_cells[(a, r)] = cl
            else:
                new_cells[(c, r)] = cl
        self._cells = new_cells
        self._fixrefs("C", a, b)
        self._rebuild_dep_graph()

    def replicatecell(self, sc: int, sr: int, dc: int, dr: int) -> None:
        if not (0 <= dc < NCOL and 0 <= dr < NROW):
            return
        self._spill_predirty(dc, dr)
        src = self.cell(sc, sr)
        if not src:
            # Source is empty -- clear destination, including its deps.
            if (dc, dr) in self._cells:
                self._cells.pop((dc, dr), None)
                self._clear_deps((self._active.name, dc, dr))
            return
        if src.type != FORMULA:
            # Non-formula: copy text and styling, route through bulk-set
            # path so dep graph entries are cleared.
            self._setcell_no_recalc(dc, dr, src.text)
            dst = self._cells.get((dc, dr))
            if dst is not None:
                _copy_style(src, dst)
            return

        # Formula: rewrite refs by replicate offset.
        whole = self.mode != Mode.PYTHON
        self._setcell_no_recalc(dc, dr, adjust_refs(src.text, dc - sc, dr - sr, whole))
        dst = self._cells.get((dc, dr))
        if dst is not None:
            _copy_style(src, dst)

    def fmtrange(self, c1: int, r1: int, c2: int, r2: int) -> str:
        if c1 == c2 and r1 == r2:
            return cellname(c1, r1)
        a = cellname(c1, r1)
        return f"{a}...{col_name(c2)}{r2 + 1}"

    def _load_cells_into_active(self, rows: list[Any] | dict[str, Any]) -> None:
        """Load a sheet's ``cells`` into the active sheet: a v1/v2 rows array,
        or the sparse ``{"A1": cell}`` object `_encode_sheet_rows` writes for
        a sheet whose cells are far apart."""
        if isinstance(rows, dict):
            for key, v in rows.items():
                m = ref(key) if isinstance(key, str) else None
                if m is not None and m[0] == len(key):
                    self._load_cell(m[1], m[2], v)
            return
        for r_idx, row in enumerate(rows):
            if r_idx >= NROW or not isinstance(row, list):
                continue
            for c_idx, v in enumerate(row):
                if c_idx >= NCOL:
                    break
                self._load_cell(c_idx, r_idx, v)

    def _load_cell(self, c_idx: int, r_idx: int, v: Any) -> None:
        """Load one encoded cell: a value, or ``{"v": value, ...style}``."""
        if not (0 <= c_idx < NCOL and 0 <= r_idx < NROW):
            return
        cell_bold = 0
        cell_underline = 0
        cell_italic = 0
        cell_fmt = ""
        cell_fmtstr = ""
        xstyle: XStyle | None = None
        legacy = False
        cse: tuple[int, int] | None = None
        cached: Any = None
        label = False
        if isinstance(v, dict):
            label = v.get("label") is True
            cell_bold = 1 if v.get("bold") else 0
            cell_underline = 1 if v.get("underline") else 0
            cell_italic = 1 if v.get("italic") else 0
            fmt_val = v.get("fmt", "")
            cell_fmtstr = v.get("fmtstr", "")
            if not isinstance(fmt_val, str) or not isinstance(cell_fmtstr, str):
                raise ValueError(f"{cellname(c_idx, r_idx)}: fmt and fmtstr must be strings")
            cell_fmt = fmt_val[:1]
            cell_fmtstr = cell_fmtstr[:255]
            xstyle = XStyle.from_json(v.get("style"))
            legacy = v.get("legacy") is True
            cse = _json_cse(v.get("cse"))
            cached = _json_cached(v.get("cached"))
            v = v.get("v", None)
        if v is None or (isinstance(v, str) and v == ""):
            if xstyle is not None:
                self._ensure_cell(c_idx, r_idx).xstyle = xstyle  # a styled blank
            return
        if isinstance(v, str):
            text = v
        elif isinstance(v, bool):
            text = "TRUE" if v else "FALSE"
        elif isinstance(v, (int, float)):
            if isinstance(v, int) or (abs(v) < 1e15 and v == int(v)):
                text = str(int(v))
            else:
                # repr round-trips a double; "%g" kept 6 digits.
                text = repr(v)
        else:
            return
        if label:
            # Marked, so an edit that keeps the text keeps a label.
            self._put_label(c_idx, r_idx, _label_text(text))
        else:
            self._setcell_no_recalc(c_idx, r_idx, text)
        cl = self._cells.get((c_idx, r_idx))
        if not cl:
            return
        cl.bold = cell_bold
        cl.underline = cell_underline
        cl.italic = cell_italic
        cl.fmt = cell_fmt
        cl.fmtstr = cell_fmtstr
        cl.xstyle = xstyle
        cl.legacy = legacy and cl.type == FORMULA
        cl.cse = cse if cl.type == FORMULA else None
        cl.cached = cached if cl.type == FORMULA else None

    def jsonload(self, filename: str, policy: Any = None) -> int:
        self.io_error = None
        try:
            with open(filename, "rb") as f:
                raw = f.read()
            digest = policy.digest if policy is not None else ""
            if digest and hashlib.sha256(raw).hexdigest() != digest:
                self.io_error = "the file changed after it was approved"
                return -1
            d = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            self.io_error = str(exc)
            return -1

        # A workbook is a JSON *object*. `[]`, `null`, a bare number or string
        # are all valid JSON and decode without error, so the type has to be
        # checked before anything reads a key off it -- otherwise a malformed
        # file raises AttributeError out of a function documented to report
        # failure by returning -1.
        if not isinstance(d, dict):
            return -1

        version = d.get("version", 1)
        if not isinstance(version, int) or version > FILE_VERSION:
            return -1

        # Field types are checked here, above the reset, for the same reason
        # the document type is: the loader must report a malformed file by
        # returning -1, not by raising out of the middle of a half-applied
        # load. `code` and `requires` are the two fields whose contents are
        # handed to something that assumes a string -- `ast.parse` and the
        # requirement regex -- so a JSON number or object in either one took
        # the load path out with an AttributeError or TypeError *after* the
        # workbook had already been cleared.
        if "code" in d and not isinstance(d["code"], str):
            return -1
        requires_field = d.get("requires")
        if isinstance(requires_field, list) and not all(isinstance(r, str) for r in requires_field):
            return -1

        # A malformed nested field, or a recalc that raises, is found only
        # while loading, after the reset.
        rc = self._load_or_restore(lambda: self._jsonload_into(d, policy))
        if rc == 0:
            self._on_disk[os.path.realpath(filename)] = hashlib.sha256(raw).hexdigest()
        return rc

    def _reset_workbook(self) -> None:
        """Drop every sheet and workbook-level field before a load.

        A load *replaces* the workbook; it does not merge into it. Without an
        explicit reset the v1 path wrote its cells into whichever sheet was
        already open, so anything outside the incoming payload survived -- a
        second workbook silently inherited the first one's data. Worse, a file
        whose code the policy refused kept the *previous* workbook's code, and
        its functions stayed callable, which is precisely what refusing to
        load code is meant to prevent.
        """
        self.sheets = [Sheet()]
        self.active = 0
        self.clear_all()  # also drops the workbook-wide dep graph
        self.names = []
        self.tables = []
        self.code_functions = {}
        self.links = {}
        self.link_parts = []
        self.xlsx_origin = ("", "")
        self.models = {}
        self.data_items = {}
        self.iterate = None
        self.libs = []
        self.requires = []
        self.code = ""
        self.withheld_code = ""
        self.code_error = None
        self.python_trusted = True
        self._module_errors = []
        self.load_warnings = []
        # Rebuild the eval namespace from the bare base: a previous workbook's
        # libs and required modules must not stay reachable either.
        self._eval_globals = _make_eval_globals()

    def _jsonload_into(self, d: dict[str, Any], policy: Any) -> None:
        """Replace the workbook with the decoded file ``d``; may raise part-way."""
        self._reset_workbook()

        if "mode" in d:
            parsed = Mode.parse(d.get("mode"))
            self.mode = parsed if parsed is not None else Mode.PYTHON
        else:
            self.mode = Mode.PYTHON

        self.python_trusted = policy is None or policy.load_code

        # Only adopt the file's code when the policy allows it. The reset above
        # already cleared any inherited code, so a refusal now means "no code",
        # not "whatever was loaded before".
        if policy is None or policy.load_code:
            self.code = d.get("code", "")
        else:
            self.withheld_code = d.get("code", "")

        libs = d.get("libs", [])
        if isinstance(libs, list):
            self.libs = [str(lib) for lib in libs]
            for lib in self.libs:
                self.load_lib(lib)
        self._apply_mode_libs()

        requires = d.get("requires", [])
        if isinstance(requires, list):
            self.requires = requires
            # No policy means the caller vouched for the file (the library
            # API, not a UI open), so unclassified modules are theirs to
            # allow; a policy decides for itself.
            approved = requires if policy is None else policy.approved_modules
            allow_unknown = True if policy is None else policy.allow_unknown
            if approved:
                self.load_requires(approved, allow_unknown=allow_unknown)

        names_dict = d.get("names", {})
        self.names = []
        # Structured fields are as untrusted as the top level: `names` may be a
        # list, and an entry's range may be a number, which would fail on
        # `.items()` and on the `"!" in rng` test respectively.
        if not isinstance(names_dict, dict):
            names_dict = {}
        for name, rng in names_dict.items():
            if not isinstance(name, str) or not isinstance(rng, str):
                continue
            scope, _, bare = name.rpartition("!")
            nr = NamedRange(name=bare, scope=scope or None)
            if rng.startswith("="):
                nr.formula = rng
                self.names.append(nr)
                continue
            # A ``Sheet!A1:B3`` name carries an explicit sheet; a bare
            # ``A1:B3`` stays sheet-agnostic.
            if "!" in rng:
                sheet_part, _, rng = rng.rpartition("!")
                nr.sheet = sheet_part or None
            r = ref(rng)
            if r:
                n, c1, r1 = r
                nr.c1 = c1
                nr.r1 = r1
                rest = rng[n:]
                if rest.startswith(":"):
                    r2 = ref(rest[1:])
                    if r2:
                        _, c2, row2 = r2
                        nr.c2 = c2
                        nr.r2 = row2
                    else:
                        nr.c2 = c1
                        nr.r2 = r1
                else:
                    nr.c2 = c1
                    nr.r2 = r1
                self.names.append(nr)

        for nr in self.names:
            m = ref(nr.name)
            if m is not None and m[0] == len(nr.name):
                self.load_warnings.append(
                    f"name {nr.name} reads as a cell reference, since columns now reach XFD;"
                    " rename it"
                )

        it = d.get("iterate")
        self.iterate = None
        if isinstance(it, dict):
            self.iterate = iterate_setting(it.get("count"), it.get("delta"))
            if self.iterate is None:
                self.load_warnings.append("iterate setting is invalid; cycles give #CIRC!")

        # LP model definitions (see `:opt def NAME ...`). Stored as a
        # mapping `name -> {sense, objective, vars, constraints, bounds?}`
        # of *spec strings* the user typed -- not pre-resolved cell
        # coordinates. Parsing is deferred to `:opt run`; an unparseable
        # entry surfaces there, not silently at load time.
        models_dict = d.get("models", {})
        self.models = {}
        if isinstance(models_dict, dict):
            from .opt import OptError, OptModel

            for mname, mdata in models_dict.items():
                if not isinstance(mname, str) or not isinstance(mdata, dict):
                    continue
                try:
                    self.models[mname] = OptModel.from_json(mdata)
                except OptError:
                    # Skip malformed entries rather than aborting the load.
                    # The user can re-define via `:opt def` to overwrite.
                    continue

        items_dict = d.get("data_items", {})
        self.data_items = {}
        if isinstance(items_dict, dict):
            from .dataitems import DataItem, DataItemError

            for iname, idata in items_dict.items():
                if not isinstance(iname, str):
                    continue
                try:
                    self.data_items[iname] = DataItem.from_json(idata)
                except DataItemError as exc:
                    self.load_warnings.append(f"data item {iname} dropped: {exc}")

        fmt_dict = d.get("format", {})
        if not isinstance(fmt_dict, dict):
            fmt_dict = {}
        w = fmt_dict.get("width", 0)
        # A non-numeric width would raise from the comparison, not just be
        # ignored; bool is an int subclass but never lands in 4..40.
        if isinstance(w, (int, float)) and 4 <= w <= 40:
            self.cw = int(w)
        elif not self.cw:
            self.cw = CW_DEFAULT
        # The `:gf` default. Absent, the current default (from config) stays.
        font = fmt_dict.get("font")
        self.font = None
        if isinstance(font, dict):
            face, size = font.get("name"), font.get("size")
            if (
                isinstance(face, str)
                and 0 < len(face) <= 31
                and isinstance(size, (int, float))
                and not isinstance(size, bool)
                and 1 <= size <= 409
            ):
                self.font = (face, float(size))
        f = fmt_dict.get("fmt")
        if isinstance(f, str) and len(f) == 1 and f in "LRIGD$%*":
            self.fmt = f

        # Sheet population. v2 has a `sheets` array of {name, cells};
        # v1 has top-level `cells` (single sheet).
        sheets_payload = d.get("sheets")
        if isinstance(sheets_payload, list) and sheets_payload:
            # v2: replace the auto-created Sheet1 with the saved sheets.
            self.sheets = []
            for entry in sheets_payload:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name")
                if not isinstance(name, str) or not name:
                    continue
                # add_sheet rejects duplicates; if a save somehow has
                # them, tolerate by appending a numeric suffix.
                final_name = name
                suffix = 1
                while self._sheet_by_name(final_name) is not None:
                    final_name = f"{name}_{suffix}"
                    suffix += 1
                sh = Sheet(name=final_name)
                sh.widths = _decode_widths(entry.get("widths"))
                sh.merges, sh.heights = _decode_layout(entry.get("merges"), entry.get("heights"))
                sh.hidden_rows = _decode_rows(entry.get("hidden_rows"))
                sh.filtered_rows = sh.hidden_rows & _decode_rows(entry.get("filtered_rows"))
                freeze = entry.get("freeze")
                if (
                    isinstance(freeze, list)
                    and len(freeze) == 2
                    and all(type(v) is int for v in freeze)
                    and 0 <= freeze[0] < NCOL
                    and 0 <= freeze[1] < NROW
                ):
                    sh.tc, sh.tr = freeze
                sh.load_model(entry.get("model"))
                self.sheets.append(sh)
                self.active = len(self.sheets) - 1
                cells_payload = entry.get("cells", [])
                if isinstance(cells_payload, (list, dict)):
                    self._load_cells_into_active(cells_payload)
            if not self.sheets:
                self.sheets = [Sheet()]
                self.active = 0
            else:
                # Pick the requested active sheet (by name); fall back
                # to the first sheet if absent or unknown.
                requested = d.get("active")
                if isinstance(requested, str):
                    for i, s in enumerate(self.sheets):
                        if s.name == requested:
                            self.active = i
                            break
                    else:
                        self.active = 0
                else:
                    self.active = 0
        else:
            # v1: load into the auto-created Sheet1.
            rows = d.get("cells", [])
            if isinstance(rows, list):
                self._load_cells_into_active(rows)

        self.tables = _json_tables(d.get("tables"), {s.name for s in self.sheets})
        self.links = {
            name.casefold(): self._link_sheet(name, cached)
            for name, cached in _json_links(d.get("links")).items()
        }

        # Single recalc at the end. Per-cell `_refresh_deps` already
        # populated the dep graph during the load loop, so flag it as
        # built and skip the redundant rebuild inside `_recalc_topo`.
        # Tables arrive after the cells, so a structured reference needs
        # the rebuild. LEGACY mode never built a graph; no flag.
        if self.mode != Mode.PYTHON:
            self._dep_graph_built = not self.tables
        self.recalc()

    def _encode_sheet_rows(
        self, cells: dict[tuple[int, int], Cell]
    ) -> list[list[Any]] | dict[str, Any]:
        """Encode one sheet's cell store as a v2 ``cells`` rows list, or as a
        ``{"A1": cell}`` object when the rows list would be mostly holes."""
        # SPILL cells are derived from their anchor's formula and are not
        # persisted -- they are rebuilt when the anchor recomputes on load.
        kept = {
            pos: cl
            for pos, cl in cells.items()
            if cl.type not in (EMPTY, SPILL) or cl.xstyle is not None
        }
        maxr = max((r for _, r in kept), default=-1)
        maxc = max((c for c, _ in kept), default=-1)
        if (maxr + 1) * (maxc + 1) > max(10_000, 4 * len(kept)):
            # One cell at XFD1048576 would otherwise write 17 billion nulls.
            ordered = sorted(kept.items(), key=lambda kv: (kv[0][1], kv[0][0]))
            return {cellname(c, r): self._encode_cell(cl) for (c, r), cl in ordered}
        rows: list[list[Any]] = []
        for r in range(maxr + 1):
            rows.append([self._encode_cell(kept.get((c, r))) for c in range(maxc + 1)])
        return rows

    def _encode_cell(self, sc: Cell | None) -> Any:
        """One cell for a JSON ``cells`` entry: its value, or a dict with style."""
        if sc is None:
            return None
        if sc.type in (EMPTY, SPILL):  # a spill cell's value is rebuilt on load
            return {"v": None, "style": sc.xstyle.to_json()} if sc.xstyle else None
        val: Any
        if is_constant(sc):
            val = sc.text  # TRUE or an error code reloads as itself
        elif sc.type == NUM:
            if math.isinf(sc.val):
                # JSON has no infinity. Only a solver or goal seek writes
                # one; the text reloads as a label.
                val = "1e999" if sc.val > 0 else "-1e999"
            elif math.isnan(sc.val):
                val = None  # no text reloads as NaN
            elif abs(sc.val) < 1e15 and sc.val == int(sc.val):
                val = int(sc.val)
            else:
                val = sc.val
        else:
            val = sc.text
        # A label whose text would load back as a number or formula
        # (an imported "00123") says so; older readers ignore the key.
        label = sc.type == LABEL and (
            sc.text.startswith("=")
            or parse_number(sc.text.rstrip()) is not None
            or _constant(sc.text) is not None
        )
        has_style = (
            sc.bold
            or sc.underline
            or sc.italic
            or sc.fmt
            or sc.fmtstr
            or label
            or sc.xstyle
            or sc.legacy
            or sc.cse is not None
            or sc.cached is not None
        )
        if not has_style:
            return val
        styled: dict[str, Any] = {"v": val}
        if label:
            styled["label"] = True
        if sc.bold:
            styled["bold"] = True
        if sc.underline:
            styled["underline"] = True
        if sc.italic:
            styled["italic"] = True
        if sc.fmt:
            styled["fmt"] = sc.fmt
        if sc.fmtstr:
            styled["fmtstr"] = sc.fmtstr
        if sc.xstyle:
            styled["style"] = sc.xstyle.to_json()
        if sc.legacy:
            styled["legacy"] = True
        if sc.cse is not None:
            styled["cse"] = list(sc.cse)
        if sc.cached is not None:
            styled["cached"] = (
                str(sc.cached) if isinstance(sc.cached, ExcelErrorType) else sc.cached
            )
        return styled

    def jsonsave(self, filename: str) -> int:
        out: dict[str, Any] = {"version": FILE_VERSION, "mode": self.mode.name}

        if self.libs:
            out["libs"] = self.libs

        if self.requires:
            out["requires"] = self.requires

        if self.code or self.withheld_code:
            out["code"] = self.code or self.withheld_code

        if self.names:
            out["names"] = {}
            for nr in self.names:
                # A sheet-scoped name keys as `Sheet!Name`; a name cannot hold `!`.
                if nr.formula is not None:
                    out["names"][nr.key] = nr.formula
                    continue
                a = cellname(nr.c1, nr.r1)
                rng = f"{a}:{col_name(nr.c2)}{nr.r2 + 1}"
                # A sheet-qualified name serialises as ``Sheet!A1:B3`` so the
                # sheet survives the round-trip; sheet-agnostic names keep the
                # bare ``A1:B3`` form (backward compatible with v1/v2 files).
                if nr.sheet:
                    rng = f"{nr.sheet}!{rng}"
                out["names"][nr.key] = rng

        if self.tables:
            out["tables"] = [
                {
                    "name": t.name,
                    "sheet": t.sheet,
                    "ref": f"{cellname(t.c1, t.r1)}:{cellname(t.c2, t.r2)}",
                    "columns": list(t.columns),
                    "header": t.header,
                    "totals": t.totals,
                    **({"style": t.style} if t.style else {}),
                }
                for t in self.tables
            ]

        if self.models:
            out["models"] = {name: m.to_json() for name, m in self.models.items()}

        if self.data_items:
            out["data_items"] = {name: it.to_json() for name, it in self.data_items.items()}

        if self.iterate is not None:
            out["iterate"] = {"count": self.iterate[0], "delta": self.iterate[1]}

        if self.links:
            out["links"] = {
                sh.name: {
                    cellname(c, r): str(cl.err) if cl.err is not None else _link_value(cl)
                    for (c, r), cl in sorted(sh._cells.items(), key=lambda kv: kv[0][::-1])
                }
                for sh in self.links.values()
            }

        out["format"] = {"width": self.cw}
        if self.font:
            out["format"]["font"] = {"name": self.font[0], "size": self.font[1]}
        if self.fmt:
            out["format"]["fmt"] = self.fmt

        # v2: per-sheet payload. Active sheet recorded by name so the
        # round-trip restores the user's view even when sheet order
        # changes.
        out["active"] = self._active.name
        out["sheets"] = []
        for s in self.sheets:
            entry: dict[str, Any] = {"name": s.name, "cells": self._encode_sheet_rows(s._cells)}
            if s.merges:
                entry["merges"] = [f"{cellname(a, b)}:{cellname(c, d)}" for a, b, c, d in s.merges]
            if s.heights:
                entry["heights"] = {str(r): h for r, h in sorted(s.heights.items())}
            if s.hidden_rows:
                entry["hidden_rows"] = sorted(s.hidden_rows)
            if s.filtered_rows:
                entry["filtered_rows"] = sorted(s.filtered_rows)
            if s.widths:
                # Omitted when empty, so a workbook never touched by a
                # graphical frontend serializes exactly as it did before.
                entry["widths"] = {str(c): w for c, w in sorted(s.widths.items())}
            if s.tc or s.tr:
                entry["freeze"] = [s.tc, s.tr]
            if s.model_text:
                entry["model"] = s.model_json()
            out["sheets"].append(entry)

        def write(path: str) -> None:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(out, f, indent=2, allow_nan=False)
                f.write("\n")

        return self._save_via(filename, write)

    def _save_via(self, filename: str, write: Callable[[str], object]) -> int:
        """Write ``filename`` atomically with ``write``; 0, or -1 with ``io_error`` set."""
        self.io_error = None
        digest = ""

        def hashed(tmp: str) -> None:
            nonlocal digest
            write(tmp)
            digest = _file_digest(tmp)

        try:
            _write_atomic(filename, hashed)
        except Exception as exc:  # noqa: BLE001
            self.io_error = str(exc) or type(exc).__name__
            return -1
        self._on_disk[os.path.realpath(filename)] = digest
        return 0

    def changed_on_disk(self, filename: str) -> bool:
        """Whether ``filename`` was changed by someone else since it was loaded or saved here.

        True too for the workbook's own file when it was opened as a new one
        and has since been created. False for a file that is gone.
        """
        path = os.path.realpath(filename)
        known = self._on_disk.get(path)
        if known is None and not (self.filename and os.path.realpath(self.filename) == path):
            return False
        try:
            return _file_digest(path) != known
        except FileNotFoundError:
            return False
        except OSError:
            return True  # it cannot be compared, so ask

    def xlsxload(self, filename: str, policy: Any = None) -> int:
        """Load an xlsx. ``policy`` decides whether its models may run, as for JSON."""
        self.io_error = None
        try:
            with open(filename, "rb") as f:
                raw = f.read()
            digest = policy.digest if policy is not None else ""
            if digest and hashlib.sha256(raw).hexdigest() != digest:
                self.io_error = "the file changed after it was approved"
                return -1
            sheet_order, cells, fallbacks, cse = _xlsx_read_cells(filename)
        except Exception as exc:  # noqa: BLE001
            self.io_error = str(exc) or type(exc).__name__
            return -1

        def load() -> None:
            self._xlsxload_into(filename, sheet_order, cells, fallbacks, cse)
            self._xlsx_models(raw, policy)

        rc = self._load_or_restore(load)
        if rc == 0:
            self._on_disk[os.path.realpath(filename)] = hashlib.sha256(raw).hexdigest()
        return rc

    def _xlsx_models(self, raw: bytes, policy: Any) -> None:
        """Data items and sheet models from the xlsx's gridcalc part, if it has one."""
        import io
        import zipfile

        from . import xlsxmodel
        from .dataitems import DataItem, DataItemError

        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                doc = xlsxmodel.read(z)
        except zipfile.BadZipFile:
            doc = None
        self.python_trusted = policy is None or policy.load_code
        if doc is None:
            return
        items = doc.get("data_items")
        for iname, idata in (items if isinstance(items, dict) else {}).items():
            if not isinstance(iname, str):
                continue
            try:
                self.data_items[iname] = DataItem.from_json(idata)
            except DataItemError as exc:
                self.load_warnings.append(f"data item {iname} dropped: {exc}")
        models = doc.get("models")
        for sheet, m in (models if isinstance(models, dict) else {}).items():
            sh = self._sheet_by_name(sheet) if isinstance(sheet, str) else None
            if sh is None:
                self.load_warnings.append(f"model for missing sheet {sheet} dropped")
                continue
            sh.load_model(m)

    def _xlsxload_into(
        self,
        filename: str,
        sheet_order: list[str],
        cells: list[tuple[Any, ...]],
        fallbacks: int,
        cse: dict[tuple[str, int, int], tuple[int, int]],
    ) -> None:
        """Replace the workbook with the cells ``_xlsx_read_cells`` returned."""
        self._reset_workbook()
        self.mode = Mode.EXCEL
        self._apply_mode_libs()

        # Replace the auto-created Sheet1 with the first xlsx sheet
        # (preserves the source workbook's first-sheet name) and add
        # the rest, empty ones included.
        if sheet_order:
            self.sheets[0].name = sheet_order[0]
            for extra in sheet_order[1:]:
                # Tolerate duplicate names by appending a numeric
                # suffix; OpenXLSX itself rejects duplicates so this
                # branch is defensive.
                final_name = extra
                suffix = 1
                while any(s.name == final_name for s in self.sheets):
                    final_name = f"{extra}_{suffix}"
                    suffix += 1
                self.sheets.append(Sheet(name=final_name))
        sheet_index = {name: i for i, name in enumerate(sheet_order)}

        # Import simple defined names as sheet-qualified named ranges, so
        # formulas like `=SUM(SalesData)` resolve.
        self.xlsx_origin = _xlsx_read_origin(filename)
        root = _xlsx_workbook_xml(filename)
        self.names = [
            NamedRange(name=nm, c1=c1, r1=r1, c2=c2, r2=r2, sheet=sh, scope=sc)
            for (nm, sh, c1, r1, c2, r2, sc) in _xlsx_read_defined_names(root, sheet_order)
        ]
        taken = {nr.key for nr in self.names}
        self.names += [
            NamedRange(name=nm, formula=f, scope=sc)
            for nm, f, sc in _xlsx_read_formula_names(root, taken, sheet_order)
        ]
        self.tables = _xlsx_read_tables(filename, root)
        # `cw` is workbook-wide in gridcalc, so the first sheet's default sets it.
        sheet_widths = _xlsx_read_widths(filename, root)
        for sh in self.sheets:
            _, sh.widths, (sh.tc, sh.tr) = sheet_widths.get(sh.name, (None, {}, (0, 0)))
        default = sheet_widths.get(sheet_order[0], (None, {}, (0, 0)))[0] if sheet_order else None
        if default is not None and 4 <= round(default) <= 40:
            self.cw = round(default)
        # 1462 days separate the 1904 and 1900 epochs. A value under 1 is a
        # time of day, which has no epoch.
        date_shift = 1462.0 if _xlsx_date1904(root) else 0.0
        self.iterate = _xlsx_iterate(root)

        # Each value is stored by its xlsx type, not re-parsed as input text:
        # the string "00123" stays text and "TRUE" the boolean stays a boolean.
        from .formula.errors import parse_error_literal

        dropped = 0
        rich_errors = _xlsx_rich_errors(filename, root)
        for sname, c, r, kind, value, numfmt_code, numfmt_id, style in cells:
            if not (0 <= c < NCOL and 0 <= r < NROW):
                dropped += 1
                continue
            self.active = sheet_index[sname]
            datefmt = normalise_format(numfmt_code, numfmt_id)
            if kind == "s":
                # An empty string is a cell, not a blank: ISBLANK is FALSE, ="" TRUE.
                self._put_label(c, r, _label_text(value) if value else '"')
            elif kind == "e":
                value = rich_errors.get((sname, c, r), value)
                if parse_error_literal(value) is not None:
                    self._put_constant(c, r, value)
                else:
                    self._put_label(c, r, _label_text(value))
            elif kind == "b":
                self._put_constant(c, r, "TRUE" if value else "FALSE")
            elif kind == "n":
                if not math.isfinite(value):
                    continue
                if datefmt and value >= 1:
                    value += date_shift
                self._setcell_no_recalc(c, r, _number_text(value))
            else:
                self._setcell_no_recalc(c, r, value)
            cl = self._cells.get((c, r))
            if cl is None:
                continue
            # Any formula Excel did not store as an array formula is legacy.
            cl.legacy = kind == "f" and cl.type == FORMULA
            cl.cse = cse.get((sname, c, r)) if cl.type == FORMULA else None
            cl.bold, cl.italic, cl.underline = style & 1, (style >> 1) & 1, (style >> 2) & 1
            cl.fmtstr = datefmt or _fmtstr_for_xlsx_code(numfmt_code, numfmt_id)
            if cl.type in (NUM, FORMULA):
                cl.fmt = "L" if style & 8 else "R" if style & 16 else ""
        external = {
            (s.name, c, r)
            for s in self.sheets
            for (c, r), cl in s._cells.items()
            if cl.type == FORMULA and _EXTERNAL_RE.search(cl.text)
        }
        link_cells, self.link_parts = _xlsx_read_links(filename, root)
        self.links = {
            name.casefold(): self._link_sheet(name, cached) for name, cached in link_cells.items()
        }
        named = self._dep_named_ranges()
        for (sname, c, r), saved in _xlsx_read_saved_values(filename, root, external).items():
            ext = self.sheets[sheet_index[sname]]._cells[(c, r)]
            if not self._reads_cached_links(ext, sname, named):
                ext.cached = saved
        if self.iterate is not None:
            # A cycle iterates from its current values, as in Excel: those it saved.
            formulas = {
                (s.name, c, r)
                for s in self.sheets
                for (c, r), cl in s._cells.items()
                if cl.type == FORMULA
            }
            for (sname, c, r), saved in _xlsx_read_saved_values(filename, root, formulas).items():
                self._store_formula_result(self.sheets[sheet_index[sname]]._cells[(c, r)], saved)
        self.font, xstyled, layouts = _xlsx_read_formatting(filename, root)
        for sname, (merges, heights, hidden, autofilter) in layouts.items():
            if sname in sheet_index:
                sh = self.sheets[sheet_index[sname]]
                sh.merges = [m for m in merges if _on_grid(*m)]
                sh.heights = {r: h for r, h in heights.items() if 0 <= r < NROW}
                sh.hidden_rows = {r for r in hidden if 0 <= r < NROW}
                sh.autofilter = autofilter
                sh.filtered_rows = sh.hidden_rows & _filter_rows(sh, self.tables)
        for sname, positions in xstyled.items():
            if sname not in sheet_index:
                continue
            store = self.sheets[sheet_index[sname]]._cells
            for (c, r), st in positions.items():
                if not (0 <= c < NCOL and 0 <= r < NROW):
                    continue
                cl = store.get((c, r))
                if cl is None:
                    cl = store[(c, r)] = Cell()
                if cl.type != LABEL and st.halign in ("left", "right"):
                    st = st.with_(halign=None)  # `fmt` L/R already says it
                cl.xstyle = st or None
                if cl.type == EMPTY and cl.xstyle is None:
                    del store[(c, r)]
        self.active = 0
        if dropped:
            self.load_warnings.append(
                f"{dropped} cells beyond {NCOL} columns x {NROW} rows were not imported"
            )
        if fallbacks:
            self.load_warnings.append(
                f"{fallbacks} shared or array formulas were imported as their cached values"
            )

        # One full recalc, which rebuilds the dep graph, so every formula sees
        # the final workbook, including cross-sheet names loaded out of order.
        self.recalc()
        self.dirty = 0
        self.filename = filename

    @staticmethod
    def _link_sheet(name: str, cached: dict[tuple[int, int], Any]) -> Sheet:
        sh = Sheet(name=name)
        sh._cells = {at: _link_cell(v) for at, v in cached.items() if _on_grid(*at, *at)}
        return sh

    def _reads_cached_links(self, cl: Cell, sheet: str, named: dict[str, Any]) -> bool:
        """Whether formula ``cl`` reads other workbooks only through cells
        this file cached, so it can recalculate instead of keeping Excel's
        value. `INDIRECT` and `OFFSET` can reach cells outside the cache."""
        from .formula import parse

        try:
            ast = parse(cl.text.removeprefix("="))
        except FormulaError:
            return False
        if has_dynamic_refs(ast, named):
            return False
        for k in extract_deps(ast, named, formula_sheet=sheet):
            name = k.sheet if isinstance(k, RangeKey) else k[0]
            if name and name.startswith("[") and name.casefold() not in self.links:
                return False
        return True

    def _put_constant(self, c: int, r: int, text: str) -> None:
        """Store a logical or error constant on the active sheet, in any mode."""
        const = _constant(text)
        if const is None:
            self._setcell_no_recalc(c, r, text)
            return
        self._setcell_no_recalc(c, r, '"' + text)  # a label first: clears the cell
        cl = self._cells[(c, r)]
        cl.type = NUM
        cl.text, cl.val, cl.sval, cl.err = const

    def _put_label(self, c: int, r: int, text: str) -> None:
        """Store ``text`` as a label on the active sheet without parsing it."""
        if not text:
            return
        cl = self._ensure_cell(c, r)
        cl.clear()
        cl.type = LABEL
        cl.text = text
        self._clear_deps((self._active.name, c, r))
        self.dirty = 1

    def _load_or_restore(self, load: Callable[[], None]) -> int:
        """Run ``load``; if it raises, put the previous workbook back and return -1.

        A load replaces sheets, names and globals rather than mutating them, so
        restoring the attributes restores the workbook. The dep graph dicts are
        mutated in place, hence the forced rebuild.
        """
        saved = dict(self.__dict__)
        try:
            load()
        except Exception as exc:  # noqa: BLE001
            self.__dict__.clear()
            self.__dict__.update(saved)
            self._dep_graph_built = False
            self.io_error = f"{type(exc).__name__}: {exc}"
            return -1
        return 0

    def xlsxsave(self, filename: str) -> int:
        self.io_error = None
        # Empty workbook: nothing to write.
        if all(cl.type == EMPTY for s in self.sheets for cl in s._cells.values()):
            self.io_error = "workbook is empty"
            return -1
        bad = _xlsx_sheet_name_error([s.name for s in self.sheets])
        if bad:
            self.io_error = bad
            return -1

        # In EXCEL mode, formula text is preserved (with cached numeric
        # value when available). In LEGACY/HYBRID mode, gridcalc formula
        # syntax is not guaranteed to be valid Excel, so we keep the
        # historical values-only behavior.
        preserve_formulas = self.mode == Mode.EXCEL
        dep_names = self._dep_named_ranges()
        from .formula.evaluator import _param_info

        funcs = {k.lower(): v for k, v in self._eval_globals.items() if callable(v)}

        def scalar_params(name: str) -> tuple[bool, ...]:
            fn = funcs.get(name)
            return _param_info(name, fn)[0] if fn is not None else ()

        payload: list[tuple[Any, ...]] = []
        arrays: dict[str, list[tuple[str, str, bool]]] = {}
        errors: dict[str, list[tuple[str, str]]] = {}
        for s in self.sheets:
            for (c, r), cl in s._cells.items():
                if cl.type == EMPTY:
                    continue
                # A date cell is a serial plus a format; without the format
                # the file that comes back out is a column of five-digit
                # numbers, which is what "dates are neither read nor written"
                # used to mean in practice.
                numfmt, style = _xlsx_cell_style(cl, self.fmt)
                if cl.type == LABEL:
                    text = label_value(cl.text)
                    payload.append((s.name, c, r, "s", text, numfmt, style))
                elif is_constant(cl):
                    if cl.err is not None:
                        # OpenXLSX writes no error cell; the postprocess turns
                        # this formula into one.
                        payload.append((s.name, c, r, "f", cl.text, None, numfmt, style))
                        # Excel opens no `<v>#CALC!</v>`; it writes these two as
                        # `#VALUE!` plus rich-value metadata gridcalc does not write.
                        code = "#VALUE!" if cl.text in ("#CALC!", "#SPILL!") else cl.text
                        errors.setdefault(s.name, []).append((cellname(c, r), code))
                    else:
                        payload.append((s.name, c, r, "b", cl.val, numfmt, style))
                elif cl.type == NUM:
                    payload.append((s.name, c, r, "n", float(cl.val), numfmt, style))
                elif cl.type in (FORMULA, SPILL):
                    # The cached result: a bool or a finite float. A text or
                    # error result is written with no cached value.
                    val = cl.val
                    result = cl.sval if cl.err is None and not isinstance(val, bool) else None
                    cached: float | bool | None = None
                    if cl.err is None and result is None:
                        if isinstance(val, bool):
                            cached = val
                        elif math.isfinite(val):
                            cached = float(val)
                    if preserve_formulas and cl.type == FORMULA and cl.text:
                        text = _add_xl_prefixes(cl.text)
                        payload.append((s.name, c, r, "f", text, cached, numfmt, style))
                        one_cell_array = (
                            not cl.arr
                            and not cl.legacy
                            and cl.ast is not None
                            and reads_range_as_array(cl.ast, dep_names, scalar_params)
                        )
                        if cl.cse is not None:  # a legacy array formula keeps its range
                            rows, cols = cl.cse
                            span = cellname(c, r)
                            if (rows, cols) != (1, 1):
                                span += ":" + cellname(c + cols - 1, r + rows - 1)
                            arrays.setdefault(s.name, []).append((cellname(c, r), span, False))
                        elif one_cell_array:  # array evaluation in one cell: as Excel saves it
                            arrays.setdefault(s.name, []).append(
                                (cellname(c, r), cellname(c, r), True)
                            )
                        elif cl.arr:
                            # Without the dynamic-array flag Excel reads it as
                            # `=@...` and keeps one value.
                            rows, cols = cl.spill_shape or (1, 1)
                            span = cellname(c, r)
                            if (rows, cols) != (1, 1):
                                span += ":" + cellname(c + cols - 1, r + rows - 1)
                            arrays.setdefault(s.name, []).append((cellname(c, r), span, True))
                    elif result is not None:
                        payload.append((s.name, c, r, "s", result, numfmt, style))
                    elif isinstance(cached, bool):
                        payload.append((s.name, c, r, "b", cached, numfmt, style))
                    elif cached is not None:
                        payload.append((s.name, c, r, "n", cached, numfmt, style))
        # Refused rather than stripped, so the save never drops text unasked.
        for sname, c, r, *fields in payload:
            if any(isinstance(v, str) and _XML_INVALID.search(v) for v in fields):
                self.io_error = (
                    f"{sname}!{cellname(c, r)} has a control character, which xlsx cannot hold"
                )
                return -1
        for nr in self.names:
            if _XML_INVALID.search(nr.name):
                self.io_error = f"name {nr.name!r} has a control character, which xlsx cannot hold"
                return -1
        sheet_names = [s.name for s in self.sheets]
        names_xml = _xlsx_defined_names_xml(self.names, sheet_names)

        widths = {sh.name: sh.widths for sh in self.sheets}
        xstyles = {
            sh.name: {pos: cl.xstyle for pos, cl in sh._cells.items() if cl.xstyle is not None}
            for sh in self.sheets
        }
        layout = {sh.name: (sh.merges, sh.heights) for sh in self.sheets}
        hidden = {sh.name: (sh.hidden_rows, sh.autofilter) for sh in self.sheets}
        table_parts = self._xlsx_table_parts()

        def write(path: str) -> None:
            _xlsx_write_cells(path, payload, sheet_names)
            _xlsx_postprocess(
                path,
                names_xml,
                self.cw,
                widths,
                arrays,
                errors,
                xstyles,
                self.font,
                layout,
                table_parts,
                {sh.name: (sh.tc, sh.tr) for sh in self.sheets},
                self.iterate,
                hidden,
                self.link_parts if preserve_formulas else None,
                model_doc,
                self.xlsx_origin,
            )

        from . import xlsxmodel

        model_doc = xlsxmodel.payload(
            self.data_items,
            {s.name: s.model_json() for s in self.sheets if s.model_text},
        )
        return self._save_via(filename, write)

    def _xlsx_table_parts(self) -> dict[str, list[bytes]]:
        """Each sheet's table parts. A table's column names are written as
        stored, so its formulas keep reading: gridcalc does not rename a
        column when its header cell is edited, as Excel does."""
        out: dict[str, list[bytes]] = {}
        ids = [re.search(r'<table\b[^>]*?\sid="(\d+)"', t.xml or "") for t in self.tables]
        next_id = max((int(m.group(1)) for m in ids if m), default=0)
        seen: set[int] = set()
        for t, m in zip(self.tables, ids, strict=True):
            tid = int(m.group(1)) if m else 0
            if not tid or tid in seen:
                next_id += 1
                tid = next_id
            seen.add(tid)
            out.setdefault(t.sheet, []).append(_xlsx_table_xml(t, tid, t.columns))
        return out

    def csvsave(self, filename: str) -> int:
        """Export evaluated cell values to CSV."""
        maxr = -1
        maxc = -1
        for (c, r), sc in self._cells.items():
            if sc.type != EMPTY:
                if r > maxr:
                    maxr = r
                if c > maxc:
                    maxc = c

        def value(cl: Cell | None) -> str:
            if not cl or cl.type == EMPTY:
                return ""
            if cl.type == LABEL:
                return label_value(cl.text)
            if cl.err is not None:
                return ""
            if cl.sval is not None:
                return cl.sval  # a text or boolean result
            v = cl.val
            if isinstance(v, float) and math.isnan(v):
                return ""
            return str(int(v)) if abs(v) < 1e15 and v == int(v) else repr(float(v))

        def write(path: str) -> None:
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                for r in range(maxr + 1):
                    writer.writerow([value(self._cells.get((c, r))) for c in range(maxc + 1)])

        return self._save_via(filename, write)

    def csvload(self, filename: str) -> int:
        """Import cells from a CSV file. Numbers become NUM cells, the rest LABELs."""
        self.io_error = None
        try:
            with open(filename, "rb") as f:
                raw = f.read()
            content = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self.io_error = str(exc)
            return -1

        reader = csv.reader(StringIO(content))
        cells: list[tuple[int, int, str]] = []
        for r_idx, row in enumerate(reader):
            if r_idx >= NROW:
                break
            for c_idx, val in enumerate(row):
                if c_idx >= NCOL:
                    break
                val = val.strip()
                if val:
                    cells.append((c_idx, r_idx, _field_text(val)))
        # One recalc: a PYTHON-mode recalc per setcell made this quadratic.
        self.setcells_bulk(cells)
        self._on_disk[os.path.realpath(filename)] = hashlib.sha256(raw).hexdigest()
        return 0

    def pdload(self, filename: str, header: bool = True) -> int:
        """Load a CSV, TSV or JSON file into grid cells using pandas.

        CSV and TSV fields become numbers or labels, as in ``csvload``. JSON
        values keep their type: a string stays a label, a boolean becomes
        ``=TRUE``/``=FALSE``. ``header`` writes JSON column names into row 0.
        Returns -1 if pandas is not installed or the file type is unsupported.
        """
        try:
            import pandas as pd  # noqa: I001
        except ImportError:
            return -1

        self.io_error = None
        ext = os.path.splitext(filename)[1].lower()
        if ext not in _PD_EXTS:
            self.io_error = f"unsupported file type: {ext}"
            return -1
        try:
            if ext == ".json":
                df = pd.read_json(filename, dtype=False, convert_dates=False, precise_float=True)
            else:
                # All fields as text: pandas' NA markers and float parser would
                # drop "NA" labels and round 0.30000000000000004. Fixed `names`
                # pad short rows and cut long ones at NCOL, as `csvload` does.
                sep = "\t" if ext in (".tsv", ".tab") else ","
                with open(filename, newline="", encoding="utf-8") as f:
                    width = max((len(row) for row in csv.reader(f, delimiter=sep)), default=1)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", pd.errors.ParserWarning)
                    df = pd.read_csv(
                        filename,
                        sep=sep,
                        header=None,
                        names=range(min(max(width, 1), NCOL)),
                        index_col=False,
                        dtype=str,
                        keep_default_na=False,
                    )
        except Exception as exc:  # noqa: BLE001
            self.io_error = str(exc) or type(exc).__name__
            return -1

        def json_text(v: object) -> str:
            if isinstance(v, bool):
                t = "TRUE" if v else "FALSE"
                return "=" + (t.title() if self.mode == Mode.PYTHON else t)
            if isinstance(v, int):
                return str(v)
            if isinstance(v, float):
                return _number_text(v) if math.isfinite(v) else ""
            return _label_text(str(v))

        rows: list[tuple[Any, ...]] = list(df.itertuples(index=False, name=None))
        if ext == ".json" and header:
            rows.insert(0, tuple(df.columns))
        cells: list[tuple[int, int, str]] = []
        for r, row in enumerate(rows[:NROW]):
            for c, v in enumerate(row[:NCOL]):
                if v is None or (isinstance(v, float) and math.isnan(v)):
                    continue
                text = json_text(v) if ext == ".json" else _field_text(str(v).strip())
                if text:
                    cells.append((c, r, text))
        self.setcells_bulk(cells)
        return 0

    def pdsave(self, filename: str) -> int:
        """Export grid values to a CSV, TSV or JSON file, with row 0 as headers.

        Returns -1 if pandas is not installed, the file type is unsupported, or
        JSON headers repeat.
        """
        try:
            import pandas as pd  # noqa: I001
        except ImportError:
            return -1

        self.io_error = None
        ext = os.path.splitext(filename)[1].lower()
        if ext not in _PD_EXTS:
            self.io_error = f"unsupported file type: {ext}"
            return -1

        maxr = -1
        maxc = -1
        for (c, r), sc in self._cells.items():
            if sc.type != EMPTY:
                if r > maxr:
                    maxr = r
                if c > maxc:
                    maxc = c

        if maxr < 0:
            return -1

        def value(cl: Cell | None) -> Any:
            if not cl or cl.type == EMPTY:
                return None
            if cl.type == LABEL:
                return label_value(cl.text)
            if cl.err is not None:
                return None
            if isinstance(cl.val, bool):
                return cl.val if ext == ".json" else ("TRUE" if cl.val else "FALSE")
            if cl.sval is not None:
                return cl.sval  # a text result; val is a 0 placeholder
            v = float(cl.val)
            if not math.isfinite(v):
                return None
            return int(v) if v.is_integer() and abs(v) < 1e15 else v

        columns = [
            str(h) if (h := value(self._cells.get((c, 0)))) is not None else col_name(c)
            for c in range(maxc + 1)
        ]
        data = [
            [value(self._cells.get((c, r))) for c in range(maxc + 1)] for r in range(1, maxr + 1)
        ]

        if ext == ".json" and len(set(columns)) < len(columns):
            self.io_error = "JSON export needs unique headers in row 1"
            return -1

        def write(path: str) -> None:
            if ext == ".json":
                # pandas' to_json rounds floats to at most 15 digits.
                with open(path, "w", encoding="utf-8") as f:
                    records = [dict(zip(columns, row, strict=True)) for row in data]
                    json.dump(records, f, indent=2, allow_nan=False)
            else:
                sep = "\t" if ext in (".tsv", ".tab") else ","
                df = pd.DataFrame(data, columns=columns, dtype=object)
                df.to_csv(path, sep=sep, index=False)

        return self._save_via(filename, write)
