"""xlsx mode -- Excel-compatible function names for formula evaluation.

Provides IF, AND, OR, VLOOKUP, SUMIF, AVERAGE, text functions, etc.
All functions accept the same argument patterns as their Excel counterparts.
"""

from __future__ import annotations

import bisect
import calendar
import cmath
import datetime as _dt
import functools
import math
import operator
import random as _random
import re
import statistics
import sys
import urllib.parse
from collections.abc import Callable, Iterable
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
    InvalidOperation,
)
from typing import Any

from ..dates import EXCEL_EPOCH as _EPOCH
from ..dates import (
    LEAP_BUG_SERIAL,
    from_serial,
    parse_date,
    parse_time,
    to_serial,
)
from ..engine import Vec, _is_ndarray, _is_num, _scalar_or_error, _vec_per_elem
from ..formula.errors import ExcelError, explain, first_error, parse_error_literal
from ..formula.evaluator import (
    MAX_ARRAY_CELLS,
    MAX_TEXT,
    Reference,
    _to_bool,
    _to_number,
    _to_string,
    number_text,
    sig15,
    text_number,
)
from ..formula.lexer import parse_number

# -- Criteria parsing --


@functools.lru_cache(maxsize=1024)
def _wildcard_regex(pattern: str, anchored: bool = True) -> re.Pattern[str]:
    """Compile an Excel wildcard pattern. ``*`` -> ``.*``, ``?`` -> ``.``,
    ``~*`` / ``~?`` / ``~~`` escape the next char literally. ``anchored=False``
    matches anywhere (SEARCH)."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "~":  # Excel drops a trailing `~`: SEARCH("a~","a~b") is 1
            out.append(re.escape(pattern[i + 1 : i + 2]))
            i += 2
            continue
        if ch == "*":
            out.append(".*")
        elif ch == "?":
            out.append(".")
        else:
            out.append(re.escape(ch))
        i += 1
    body = "".join(out)
    return re.compile(f"^{body}$" if anchored else body, re.IGNORECASE | re.DOTALL)


def _parse_criteria(criteria: Any) -> Any:
    """Parse an Excel-style criterion into a predicate.

    Accepts numeric, bool, and string criteria. For strings: ``">5"``,
    ``">=10"``, ``"<3"``, ``"<=0"``, ``"<>0"``, ``"=5"``, ``"5"`` (equals),
    plus wildcard text patterns with ``*``, ``?``, and ``~`` escapes.
    Empty-string criteria matches blanks (None / "").
    """
    # Non-string criteria: direct equality.
    if isinstance(criteria, bool):
        cb = criteria
        return lambda x, v=cb: isinstance(x, bool) and x == v
    if criteria is None:
        criteria = 0.0  # a blank criterion cell means 0
    if isinstance(criteria, (int, float)):
        return _NumCriterion(operator.eq, criteria)
    if isinstance(criteria, ExcelError):
        return lambda x, e=criteria: x is e  # only that error, not its text

    s = str(criteria).strip()
    if s == "":
        return lambda x: x is None or x == ""
    # Blank / non-blank forms. Excel: "=" (and "") match empty cells,
    # "<>" matches any cell that is not empty, an `=""` result included.
    # Handle here so an empty operand does not fall through to the ``^$``
    # wildcard path, which wrongly treats a blank (None) cell as non-empty.
    if s == "=":
        return lambda x: x is None or x == ""
    if s == "<>":
        return lambda x: x is not None
    if s in (">", ">=", "<", "<="):
        return lambda x: False  # an empty comparison operand matches nothing
    special = _special_criterion(s)
    if special is not None:
        return special

    ops: list[tuple[str, Any]] = [
        (">=", operator.ge),
        ("<=", operator.le),
        ("<>", operator.ne),
        (">", operator.gt),
        ("<", operator.lt),
        ("=", operator.eq),
    ]

    for prefix, op in ops:
        if s.startswith(prefix):
            raw = s[len(prefix) :]
            # A date criterion (`">1/1/2020"`) is a numeric comparison: cells
            # hold serials, and as text "9/1/2020" sorts after "10/1/2020".
            n = text_number(raw.strip())
            if n is not None:
                return _NumCriterion(op, n)
            if op is operator.eq:
                regex = _wildcard_regex(raw)
                return lambda x, r=regex: isinstance(x, str) and bool(r.match(x))
            if op is operator.ne:
                regex = _wildcard_regex(raw)
                return lambda x, r=regex: not bool(r.match(str(x))) if x is not None else True
            return lambda x, o=op, v=raw: _crit_compare(o, x, v)

    # No operator prefix -- equality with wildcards if non-numeric. A bare
    # date, `"2020-01-01"`, is equality against that day's serial. Text
    # criteria match text only: `"12*"` does not match the number 1213.
    n = text_number(s)
    if n is not None:
        return _NumCriterion(operator.eq, n)
    regex = _wildcard_regex(s)
    return lambda x, r=regex: isinstance(x, str) and bool(r.match(x))


def _special_criterion(s: str) -> Any:
    """An error (`"#N/A"`, `"<>#DIV/0!"`) or logical (`"TRUE"`, `"<>false"`)
    criterion, or None. As in Excel, it compares with error or logical values
    only; the text "#N/A" or "TRUE" in a cell is a different value."""
    op, raw = "=", s
    for prefix in ("<>", "="):
        if s.startswith(prefix):
            op, raw = prefix, s[len(prefix) :]
            break
    raw = raw.strip()
    err = parse_error_literal(raw)
    if err is not None:
        target: Any = err
    elif raw.upper() in ("TRUE", "FALSE"):
        target = raw.upper() == "TRUE"
    else:
        return None

    def same(x: Any) -> bool:
        if isinstance(target, bool):
            return isinstance(x, bool) and x == target
        return x is target

    return same if op == "=" else (lambda x: not same(x))


class _NumCriterion:
    """A numeric criterion, compared at 15 significant digits.

    Only numbers match, with two exceptions from Excel (`crit-1`..`crit-9` in
    docs/dev/excel-check.md). An equality criterion also matches text that
    reads as its number: a text "3" counts for `3` and `"3"`, not for `">1"`;
    a text "5%" counts for `"$0.05"`.
    A `"<>"` criterion matches everything that is not a number, blanks and a
    text "3" included.
    """

    __slots__ = ("op", "others", "text", "v")

    def __init__(self, op: Callable[[float, float], bool], v: float) -> None:
        self.op = op
        self.v = sig15(float(v))
        self.text = op is operator.eq
        self.others = op is operator.ne

    def __call__(self, x: Any) -> bool:
        if isinstance(x, str) and self.text:
            n = text_number(x)
            return n is not None and sig15(n) == self.v
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return self.others
        return bool(self.op(sig15(float(x)), self.v))


def _crit_compare(op: Any, x: Any, v: Any) -> bool:
    """Compare text case-insensitively; anything that is not text does not match."""
    if not isinstance(x, str):
        return False
    try:
        return bool(op(x.lower(), str(v).lower()))
    except TypeError:
        return False


def _hits(pred: Any, rng: Vec) -> Iterable[bool]:
    """``pred`` over each element of ``rng``."""
    if isinstance(pred, _NumCriterion):
        op, v, others = pred.op, pred.v, pred.others
        hits = [others if r is None else op(r, v) for r in rng.rounded()]
        if pred.text:
            for i, x in enumerate(rng.data):
                if type(x) is str:
                    hits[i] = pred(x)
        return hits
    return map(pred, rng.data)


# -- Logical functions --


def IF(condition: Any, true_val: Any, false_val: Any = False) -> Any:
    """=IF(A1>0, A1, 0)"""
    return true_val if condition else false_val


def _logicals(args: tuple[Any, ...]) -> list[bool] | ExcelError:
    """The logical values among AND/OR/XOR arguments, as Excel reads them.

    Numbers count (0 is FALSE); text and blanks are skipped. The evaluator
    handles typed text before this. No logical value at all is #VALUE!.
    """
    out: list[bool] = []
    for a in args:
        for v in a.data if isinstance(a, Vec) else (a,):
            if isinstance(v, ExcelError):
                return v
            if isinstance(v, bool):
                out.append(v)
            elif isinstance(v, (int, float)):
                out.append(v != 0)
    return out if out else ExcelError.VALUE


def AND(*args: Any) -> bool | ExcelError:
    """=AND(A1>0, B1>0, C1>0)"""
    vals = _logicals(args)
    return vals if isinstance(vals, ExcelError) else all(vals)


def OR(*args: Any) -> bool | ExcelError:
    """=OR(A1>0, B1>0)"""
    vals = _logicals(args)
    return vals if isinstance(vals, ExcelError) else any(vals)


def NOT(x: Any) -> bool | ExcelError:
    """=NOT(A1>0). Text other than TRUE/FALSE is #VALUE!."""
    if isinstance(x, str):
        u = x.upper()  # no trimming: `NOT(" TRUE ")` is #VALUE!
        if u not in ("TRUE", "FALSE"):
            return ExcelError.VALUE
        return u == "FALSE"
    return not x


def IFERROR(value: Any, fallback: Any) -> Any:
    """=IFERROR(A1/B1, 0)"""
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return fallback
    if type(value).__name__ == "ExcelError":
        return fallback
    return value


# -- Math functions --


def _snap(x: float) -> Decimal:
    """``x`` at Excel's 15 significant digits, so 4.35 is 4.35 and not 4.3499..."""
    return Decimal(f"{float(x):.15g}")


def _round_dec(x: float, n: int, mode: str) -> float:
    """Round ``x`` to ``n`` decimal places (negative: left of the point)."""
    d = _snap(x)
    if int(n) < -400:  # past any double: ROUNDUP has no finite answer
        return ExcelError.NUM if mode == ROUND_UP and d != 0 else 0.0  # type: ignore[return-value]
    try:
        return float(d.quantize(Decimal(1).scaleb(-int(n)), rounding=mode))
    except InvalidOperation:  # inf/nan, or more digits than the context holds
        return float(d)


def ROUND(x: float, n: int = 0) -> float:
    """=ROUND(2.5, 0) -> 3. Halves round away from zero."""
    return _round_dec(x, n, ROUND_HALF_UP)


def ROUNDUP(x: float, n: int = 0) -> float:
    """=ROUNDUP(-3.14159, 1) -> -3.2 (away from zero)."""
    return _round_dec(x, n, ROUND_UP)


def ROUNDDOWN(x: float, n: int = 0) -> float:
    """=ROUNDDOWN(-3.14159, 1) -> -3.1 (toward zero)."""
    return _round_dec(x, n, ROUND_DOWN)


def INT(x: Any) -> Any:
    """=INT(-8.9) -> -9. Rounds down; the engine's PYTHON-mode INT truncates."""
    if isinstance(x, Vec):
        return _vec_per_elem(x, lambda v: float(math.floor(v)))
    if _is_ndarray(x):
        return x // 1
    if isinstance(x, (str, bool)):
        x = _to_number(x)  # a text or bool scalar converts, as in `="8"+0`
    return _scalar_or_error(x, lambda v: float(math.floor(v)))


def LOG(x: float, base: float = 10.0) -> float:
    """=LOG(8, 2) -> 3. Base defaults to 10, unlike math.log."""
    return math.log(float(x)) / math.log(float(base))


def LN(x: float) -> float:
    return math.log(float(x))


def PI() -> float:
    return math.pi


def ATAN2(x: float, y: float) -> float | ExcelError:
    """=ATAN2(x, y). Excel's argument order is the reverse of math.atan2."""
    if float(x) == 0 and float(y) == 0:
        return ExcelError.DIV0
    return math.atan2(float(y), float(x))


def MOD(x: float, y: float) -> float:
    """=MOD(10, 3) -> 1"""
    return x % y


def POWER(x: float, y: float) -> float | ExcelError:
    """=POWER(2, 10) -> 1024. The same rules as the ``^`` operator."""
    from ..formula.evaluator import _pow

    return _pow(float(x), float(y))  # type: ignore[no-any-return]


def SIGN(x: float) -> int:
    """=SIGN(-5) -> -1"""
    if x > 0:
        return 1
    elif x < 0:
        return -1
    return 0


# -- Aggregate functions --


def AVERAGE(*args: Any) -> float | ExcelError:
    """=AVERAGE(A1:A10) -- alias for AVG."""
    nums = _flatten_numeric(args)
    return sum(nums) / len(nums) if nums else ExcelError.DIV0


def MEDIAN(*args: Any) -> float | ExcelError:
    """=MEDIAN(A1:A10, 5)"""
    s = sorted(_flatten_numeric(args))
    n = len(s)
    if n == 0:
        return ExcelError.NUM
    mid = n // 2
    if n % 2 == 0:
        return (s[mid - 1] + s[mid]) / 2
    return s[mid]


def SUMPRODUCT(*arrays: Any) -> float | ExcelError:
    """=SUMPRODUCT(A1:A10, B1:B10, ...). Arrays must share a shape; a
    non-numeric entry makes its product 0 (Excel rule)."""
    vecs = [_as_vec(a) for a in arrays]
    if not vecs or any(v.shape != vecs[0].shape for v in vecs):
        return ExcelError.VALUE
    total = 0.0
    for row in zip(*(v.data for v in vecs), strict=True):
        if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in row):
            total += math.prod(float(x) for x in row)
    return total


def _k_data(x: Any) -> list[float] | ExcelError:
    """SMALL/LARGE values. The evaluator has converted a value typed as the
    argument (`"3.4"`, TRUE); text or a logical left here was read from a cell."""
    if isinstance(x, Vec):
        return _vec_data(x)
    if isinstance(x, ExcelError):
        return x
    return [] if isinstance(x, (bool, str)) or x is None else [float(x)]


def LARGE(array: Any, k: int) -> float | ExcelError:
    """=LARGE(A1:A10, 2) -- kth largest value."""
    data = _k_data(array)
    if isinstance(data, ExcelError):
        return data
    s = sorted(data, reverse=True)
    return s[int(k) - 1] if 1 <= int(k) <= len(s) else ExcelError.NUM


def SMALL(array: Any, k: int) -> float | ExcelError:
    """=SMALL(A1:A10, 2) -- kth smallest value."""
    data = _k_data(array)
    if isinstance(data, ExcelError):
        return data
    s = sorted(data)
    return s[int(k) - 1] if 1 <= int(k) <= len(s) else ExcelError.NUM


# -- Conditional aggregates --


def _matched_numbers(values: list[Any], hits: Iterable[bool]) -> list[float] | ExcelError:
    """Numbers in ``values`` at rows where ``hits`` is true. An error at a
    matching row propagates; an error at any other row is skipped, as in Excel."""
    out: list[float] = []
    for v, hit in zip(values, hits, strict=False):
        if not hit:
            continue
        if type(v) is float:
            out.append(v)
        elif isinstance(v, ExcelError):
            return v
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(float(v))
    return out


def SUMIF(rng: Vec, criteria: str, sum_rng: Vec | None = None) -> float | ExcelError:
    """=SUMIF(A1:A10, ">5") or =SUMIF(A1:A10, ">5", B1:B10)"""
    # A one-cell range arrives as a scalar.
    rng = _as_vec(rng)
    pred = _parse_criteria(criteria)
    values = _as_vec(sum_rng).data if sum_rng is not None else rng.data
    matches = _matched_numbers(values, _hits(pred, rng))
    return matches if isinstance(matches, ExcelError) else sum(matches)


def _matches_blank(pred: Any) -> bool:
    return any(_hits(pred, Vec([None])))


def COUNTIF(rng: Vec, criteria: str) -> int:
    """=COUNTIF(A1:A10, ">5")"""
    pred = _parse_criteria(criteria)
    rng = _as_vec(rng)
    n = sum(1 for hit in _hits(pred, rng) if hit)
    return n + rng.tail if rng.tail and _matches_blank(pred) else n


def AVERAGEIF(rng: Vec, criteria: str, avg_rng: Vec | None = None) -> float | ExcelError:
    """=AVERAGEIF(A1:A10, ">5") or =AVERAGEIF(A1:A10, ">5", B1:B10)

    With no matching numeric values Excel returns #DIV/0! (division by a
    zero count), matching AVERAGEIFS.
    """
    rng = _as_vec(rng)
    pred = _parse_criteria(criteria)
    values = _as_vec(avg_rng).data if avg_rng is not None else rng.data
    matches = _matched_numbers(values, _hits(pred, rng))
    if isinstance(matches, ExcelError):
        return matches
    return sum(matches) / len(matches) if matches else ExcelError.DIV0


# -- Lookup functions --


# VLOOKUP, HLOOKUP and MATCH exact: a blank lookup value matches no cell, not
# even a blank one (Excel's saved values, Sheetpedia `266541d...`).


def _exact_match(target: Any, candidate: Any, wildcards: bool = True) -> bool:
    """Exact match with Excel wildcard support when target is a string."""
    if wildcards and isinstance(target, str) and any(c in target for c in "*?~"):
        return bool(_wildcard_regex(target).match(str(candidate)))
    if isinstance(target, str) and isinstance(candidate, str):
        return target.lower() == candidate.lower()
    if isinstance(target, bool) != isinstance(candidate, bool):
        return False  # FALSE is not 0
    return bool(target == candidate)


def _exact_pos(lookup: Any, rng: Vec, step: int = 1, wildcards: bool = True) -> int:
    """Position of the first exact match among every ``step``-th element, or -1."""
    wild = wildcards and isinstance(lookup, str) and any(c in lookup for c in "*?~")
    index = None if wild else rng.exact_index(step)
    if index is not None:
        try:
            if isinstance(lookup, str):
                return index[0].get(lookup.lower(), -1)
            return index[1].get((isinstance(lookup, bool), lookup), -1)
        except TypeError:  # an unhashable lookup value
            pass
    data = rng.data
    return next(
        (i // step for i in range(0, len(data), step) if _exact_match(lookup, data[i], wildcards)),
        -1,
    )


def VLOOKUP(lookup: Any, table: Vec, col_idx: int, approx: Any = True) -> Any:
    """=VLOOKUP(value, A1:C10, 3, 0)

    Searches the first column of `table` for `lookup`. col_idx is 1-based
    into the row. ``approx=TRUE`` (default) does nearest-not-exceeding match
    on a sorted first column; ``approx=FALSE`` does exact match (with Excel
    wildcards when lookup is a string).
    """
    if not isinstance(table, Vec):  # Excel: text is #VALUE!, any other scalar #N/A
        return ExcelError.VALUE if isinstance(table, str) else ExcelError.NA
    ci = int(col_idx)
    data = table.data
    n = len(data)
    if n == 0 or ci <= 0:
        return ExcelError.VALUE
    cols = table.cols if table.cols else ci
    if cols <= 0 or ci > cols:
        return ExcelError.REF
    n_rows = n // cols
    if n_rows == 0:
        return ExcelError.NA

    use_approx = bool(approx) if not isinstance(approx, str) else approx != "0"
    if use_approx:
        best = _approx_pos(data[0 : n_rows * cols : cols], lookup, 1, "VLOOKUP", _LOOKUP_HINT)
        if isinstance(best, ExcelError):
            return best
    else:
        best = -1 if lookup is None else _exact_pos(lookup, table, cols)

    if not 0 <= best < n_rows:
        return ExcelError.NA
    return data[best * cols + (ci - 1)]


def HLOOKUP(lookup: Any, table: Vec, row_idx: int, approx: Any = True) -> Any:
    """=HLOOKUP(value, A1:J3, 3, 0). Like VLOOKUP but searches the first row."""
    if not isinstance(table, Vec):
        return ExcelError.VALUE if isinstance(table, str) else ExcelError.NA
    ri = int(row_idx)
    data = table.data
    n = len(data)
    if n == 0 or ri <= 0:
        return ExcelError.VALUE
    # Use shape if available; otherwise fall back to assuming row_idx rows.
    n_cols = table.cols if (table.cols and table.cols > 0) else (n // ri)
    if n_cols == 0:
        return ExcelError.NA
    n_rows = n // n_cols
    if ri > n_rows:
        return ExcelError.REF

    use_approx = bool(approx) if not isinstance(approx, str) else approx != "0"
    best = -1
    if use_approx:
        found = _approx_pos(data[:n_cols], lookup, 1, "HLOOKUP", _LOOKUP_HINT)
        if isinstance(found, ExcelError):
            return found
        best = found
    elif lookup is not None:
        for j in range(n_cols):
            if _exact_match(lookup, data[j]):
                best = j
                break

    if best < 0:
        return ExcelError.NA
    return data[(ri - 1) * n_cols + best]


def INDEX(rng: Vec, row: int, col: int | None = None, area: int = 1) -> Any:
    """=INDEX(rng, row, [col], [area_num]). 1-based row/col into a range.

    Uses ``rng.cols`` (set by the evaluator on RangeRef materialization)
    to interpret 2D shape. With cols set, ``row=0`` means whole column,
    ``col=0`` means whole row, and ``row=0, col=0`` means the whole array
    (Excel returns the entire reference when both indices are 0). On a
    single row with ``col`` omitted, ``row`` selects the column.
    """
    data = rng.data
    n = len(data)
    cols = rng.cols
    if col is None and cols and cols > 1 and n == cols:
        row, col = 1, row
    r = int(row)
    c = int(col or 0)
    if r < 0 or c < 0:
        return ExcelError.VALUE
    if int(area) != 1:  # one area only: a union reference does not parse
        return ExcelError.REF
    # A fraction that truncates to 0 is not 0 (probed): a row is #VALUE!, a
    # column only when it would select a whole row of several cells.
    if (r == 0 and float(row) != 0) or (c == 0 and float(col or 0) != 0 and r and (cols or 0) > 1):
        return ExcelError.VALUE
    if cols is None or cols <= 0:
        # Treat as 1D: single positional index. row=0, col=0 -> whole array.
        if r == 0 and c == 0:
            return Vec(list(data))
        idx = r if r > 0 else c
        if idx <= 0 or idx > n:
            return ExcelError.REF
        return data[idx - 1]
    n_rows = n // cols if cols else 0
    in_full = rng.full and 0 < r <= rng.full[0] and (0 < c <= rng.full[1] or c == 0 == cols - 1)
    if in_full and (r > n_rows or c > cols):
        return None  # a blank cell trimmed off the range
    if r < 0 or r > n_rows or c < 0 or c > cols:
        return ExcelError.REF
    if r == 0 and c == 0:
        return Vec(list(data), cols=cols)
    if r == 0:
        # Return entire column c as a 1D Vec.
        return Vec([data[i * cols + (c - 1)] for i in range(n_rows)])
    if c == 0:
        # Entire row r, shaped as a row so it spills across, not down.
        if cols == 1:
            return data[r - 1]
        return Vec(data[(r - 1) * cols : (r - 1) * cols + cols], cols=cols)
    return data[(r - 1) * cols + (c - 1)]


def MATCH(lookup: Any, rng: Vec, match_type: int = 1) -> int | ExcelError:
    """=MATCH(value, rng, [match_type]). Returns 1-based position, or #N/A.

    match_type: 0 = exact (with wildcards if lookup is text);
    1 = largest <= lookup (range sorted ascending);
    -1 = smallest >= lookup (range sorted descending).
    Excel is lenient about the magnitude: any positive value behaves as
    1 and any negative value as -1, so ``match_type`` is clamped by sign.
    """
    raw_mt = int(match_type)
    mt = 1 if raw_mt > 0 else (-1 if raw_mt < 0 else 0)
    data = rng.data
    if mt == 0:
        pos = -1 if lookup is None else _exact_pos(lookup, rng)
        return pos + 1 if pos >= 0 else ExcelError.NA
    best = _approx_pos(data, lookup, mt, "MATCH", "use match_type 0 or XMATCH")
    if isinstance(best, ExcelError):
        return best
    return best + 1 if best >= 0 else ExcelError.NA


# -- Text functions --


def _text(v: Any) -> str:
    """A value as Excel shows it in text: 100 -> "100", TRUE -> "TRUE"."""
    t = _to_string(v)
    return t if isinstance(t, str) else t.value


def CONCATENATE(*args: Any) -> str:
    """=CONCATENATE(A1, " ", B1)"""
    return "".join(_text(a) for a in args)


def CONCAT(*args: Any) -> str | ExcelError:
    """=CONCAT(A1:A3, B1) -- like CONCATENATE, but also joins ranges."""
    return _joined("".join(_text(v) for v in _flatten(args)))


def _joined(s: str) -> str | ExcelError:
    """``s``, or #CALC! past Excel's cell text limit (Excel 16.114)."""
    return ExcelError.CALC if len(s) > _MAX_TEXT else s


def LEFT(text: str, n: int = 1) -> str | ExcelError:
    """=LEFT("hello", 3) -> "hel" """
    if int(n) < 0:
        return ExcelError.VALUE
    return _text(text)[: int(n)]


def RIGHT(text: str, n: int = 1) -> str | ExcelError:
    """=RIGHT("hello", 3) -> "llo" """
    if int(n) < 0:
        return ExcelError.VALUE
    s = _text(text)
    return s[len(s) - int(n) :]


def MID(text: str, start: int, n: int) -> str | ExcelError:
    """=MID("hello", 2, 3) -> "ell" (1-based start)"""
    st = int(start) - 1
    if st < 0 or int(n) < 0:
        return ExcelError.VALUE
    return _text(text)[st : st + int(n)]


def LEN(text: Any) -> int:
    """=LEN("hello") -> 5"""
    return len(_text(text))


def TRIM(text: str) -> str:
    """=TRIM("  a   b ") -> "a b". Only the space character, as in Excel."""
    return re.sub(" +", " ", _text(text)).strip(" ")


def UPPER(text: str) -> str:
    """=UPPER("hello") -> "HELLO" """
    return _text(text).upper()


def LOWER(text: str) -> str:
    """=LOWER("HELLO") -> "hello" """
    return _text(text).lower()


def PROPER(text: str) -> str:
    """=PROPER("hello world") -> "Hello World" """
    return _text(text).title()


def SUBSTITUTE(text: str, old: str, new: str, instance: int | None = None) -> str | ExcelError:
    """=SUBSTITUTE("abab", "a", "x") -> "xbxb"
    =SUBSTITUTE("abab", "a", "x", 1) -> "xbab" (1-based instance)
    """
    s = _text(text)
    old_s = _text(old)
    new_s = _text(new)
    if instance is not None:
        instance = int(instance)
        if instance < 1:
            return ExcelError.VALUE  # as Excel, even when `old` is empty
    if not old_s:
        return s
    if instance is None:
        return s.replace(old_s, new_s)
    count = 0
    result = []
    i = 0
    while i < len(s):
        if s[i : i + len(old_s)] == old_s:
            count += 1
            if count == instance:
                result.append(new_s)
                i += len(old_s)
                continue
        result.append(s[i])
        i += 1
    return "".join(result)


def REPT(text: str, n: int) -> str | ExcelError:
    """=REPT("*", 5) -> "*****" """
    s = _text(text)
    if int(n) < 0 or len(s) * int(n) > _MAX_TEXT:
        return ExcelError.VALUE
    return s * int(n)


def EXACT(a: str, b: str) -> bool:
    """=EXACT("hello", "Hello") -> False (case-sensitive compare)"""
    return _text(a) == _text(b)


def FIND(find_text: str, within: str, start: int = 1) -> int | ExcelError:
    """=FIND("o", "hello") -> 5. 1-indexed, case-sensitive."""
    s = _text(within)
    st = int(start)
    if not 1 <= st <= max(len(s), 1):
        return ExcelError.VALUE
    idx = s.find(_text(find_text), st - 1)
    return idx + 1 if idx >= 0 else ExcelError.VALUE


def SEARCH(find_text: str, within: str, start: int = 1) -> int | ExcelError:
    """=SEARCH("l*o", "hello") -> 3. 1-indexed, case-insensitive, wildcards."""
    s = _text(within)
    st = int(start)
    if not 1 <= st <= max(len(s), 1):
        return ExcelError.VALUE
    m = _wildcard_regex(_text(find_text), anchored=False).search(s, st - 1)
    return m.start() + 1 if m else ExcelError.VALUE


def REPLACE(text: str, start: int, n: int, new: str) -> str | ExcelError:
    """=REPLACE("abcdef", 2, 3, "X") -> "aXef" """
    s = _text(text)
    i = int(start) - 1
    if i < 0 or int(n) < 0:
        return ExcelError.VALUE
    return s[:i] + _text(new) + s[i + int(n) :]


def TEXTJOIN(sep: str, ignore_empty: Any, *args: Any) -> str | ExcelError:
    """=TEXTJOIN(",", TRUE, "a", "", "b") -> "a,b" """
    skip = bool(ignore_empty)
    parts = [_text(v) for v in _flatten(args)]
    return _joined(_text(sep).join(p for p in parts if not (skip and p == "")))


def CHAR(n: int) -> str | ExcelError:
    """=CHAR(65) -> 'A'. Codes outside 1-255 are #VALUE!. The character set is
    Windows Excel's, cp1252: CHAR(128) is the euro sign. Mac Excel uses Mac Roman."""
    code = int(n)
    if not 1 <= code <= 255:
        return ExcelError.VALUE
    try:
        return bytes([code]).decode("cp1252")
    except UnicodeDecodeError:  # the five codes cp1252 leaves undefined
        return chr(code)


def CODE(text: str) -> int:
    """=CODE("A") -> 65. The inverse of CHAR: CODE("\u20ac") is 128."""
    s = _text(text)
    if not s:
        return 0
    try:
        return s[0].encode("cp1252")[0]
    except UnicodeEncodeError:
        return ord(s[0])


def VALUE(text: Any) -> float | ExcelError:
    """=VALUE("$1,000") -> 1000; VALUE("50%") -> 0.5. The text a formula's
    arithmetic would coerce, so dates and times read too."""
    if text is None:
        return 0.0
    if isinstance(text, bool):
        return ExcelError.VALUE
    if isinstance(text, (int, float)):
        return float(text)
    return _to_number(str(text).strip())


def TEXT(value: Any, fmt: str) -> str | ExcelError:
    """=TEXT(1234.5, "$#,##0.00") -> "$1,234.50". The format code is Excel's;
    see `gridcalc.numfmt`."""
    from ..numfmt import format_value

    f = _text(fmt)
    if value is None:
        value = 0.0  # a blank cell formats as 0
    if isinstance(value, bool):
        return _text(value)
    n = _to_number(value) if isinstance(value, str) else value
    if isinstance(n, ExcelError) or not isinstance(n, (int, float)):
        out = format_value(_text(value), f).text
    elif f == "":
        out = "-" if n < 0 else ""  # Excel: an empty code shows only a minus sign
    else:
        out = format_value(float(n), f, general=_general_text).text
    return ExcelError.VALUE if out is None else out


def _general_text(v: float) -> str:
    """A number in Excel's General format: at most 11 characters, sign aside;
    a longer one is rounded, or written as `1.23457E+11`."""
    s = _text(v)
    if len(s.lstrip("-")) <= 11:
        return s
    a = abs(v)
    mant = f"{v:.5E}"
    head, _, exp = mant.partition("E")
    sci = f"{head.rstrip('0').rstrip('.')}E{exp[0]}{int(exp[1:]):02d}"
    if a >= 1e11:
        return sci
    plain = round(v, max(0, 11 - len(str(int(a))) - 1))
    # The form that keeps more of the value: `-2.5E-09`, but `0.333333333`.
    if abs(float(sci) - v) < abs(plain - v):
        return sci
    return _text(plain)


# -- Date and time --
#
# Excel stores dates as serial numbers since 1899-12-30 (the offset that
# matches Excel's 1900-leap-year bug for serials > 60). Time is the
# fractional part. We use Python's datetime.date / datetime as the
# in-memory representation and convert to/from serials at the boundary.

# The conversions live in `gridcalc.dates` now: the display layer renders
# serials through a number format and the criteria parser turns ">1/1/2020"
# into one, so all three need the same epoch. Three copies of the
# 1900-leap-year offset would be three chances to disagree.
_EXCEL_EPOCH = _EPOCH
_to_serial = to_serial


def _from_serial(s: float) -> _dt.datetime:
    """As `dates.from_serial`; a negative serial raises ValueError, reported as #NUM!."""
    if s < 0:
        raise ValueError("negative date serial")
    return from_serial(s)


def NOW() -> float:
    """=NOW() -> current date+time as Excel serial."""
    return _to_serial(_dt.datetime.now())


def TODAY() -> float:
    """=TODAY() -> current date as Excel serial."""
    return _to_serial(_dt.date.today())


def DATE(year: int, month: int, day: int) -> float | ExcelError:
    """=DATE(2026, 5, 5) -> serial. Month and day overflow roll into the next
    unit (DATE(2008,14,2) is 2009-02-02); years 0-1899 have 1900 added."""
    y = int(year)
    if 0 <= y < 1900:
        y += 1900
    # Excel's 16-bit limits, probed in Excel 16.114: a month of +-32767 or
    # more is #NUM!, and a day outside -32768..32767 reads as 32767.
    if abs(float(month)) >= 32767:
        return ExcelError.NUM
    d = int(day) if -32768 <= float(day) <= 32767 else 32767
    months = int(month) - 1
    try:
        first = _dt.date(y + months // 12, months % 12 + 1, 1)
    except (ValueError, OverflowError):
        return ExcelError.NUM
    # Day overflow is serial arithmetic, so it counts Excel's 1900-02-29.
    serial = _to_serial(first) + d - 1
    return serial if 0 <= serial <= _LAST_SERIAL else ExcelError.NUM


def TIME(hour: int, minute: int, second: int) -> float | ExcelError:
    """=TIME(14, 30, 0) -> 0.604166... (fractional day). Wraps past 24h."""
    if max(int(hour), int(minute), int(second)) > 32767:  # Excel's argument limit
        return ExcelError.NUM
    total = int(hour) * 3600 + int(minute) * 60 + int(second)
    if total < 0:
        return ExcelError.NUM
    return (total % 86400) / 86400.0


def DATEVALUE(text: str) -> float | ExcelError:
    """=DATEVALUE("2026-05-05") -> serial. A time part is dropped."""
    s = str(text).strip()
    n = parse_date(s)
    if n is not None:
        # A date before 1900 is not one.
        return float(math.floor(n)) if n >= 1 else ExcelError.VALUE
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y", "%d-%b-%Y"):
        try:
            return _to_serial(_dt.datetime.strptime(s, fmt).date())
        except ValueError:
            continue
    return 0.0 if parse_time(s) is not None else ExcelError.VALUE  # a bare time is day 0


def TIMEVALUE(text: str) -> float | ExcelError:
    """=TIMEVALUE("14:30:00") -> 0.604166... The day part is dropped, so
    `"25:00"` and `"1/2 1:00"` are both 1:00."""
    s = str(text).strip()
    n = parse_time(s)
    if n is None:
        n = parse_date(s)
    return ExcelError.VALUE if n is None else n - math.floor(n)


def _ymd(serial: float) -> tuple[int, int, int]:
    """Year, month, day of ``serial``, including Excel's 1900-01-00 and 1900-02-29."""
    if serial < 0:
        raise ValueError("negative date serial")
    days = int(serial)
    if days == 0:
        return 1900, 1, 0
    if days == LEAP_BUG_SERIAL:
        return 1900, 2, 29
    d = _from_serial(float(serial))
    return d.year, d.month, d.day


def YEAR(serial: float) -> int:
    """=YEAR(DATE(2026,5,5)) -> 2026"""
    return _ymd(serial)[0]


def MONTH(serial: float) -> int:
    return _ymd(serial)[1]


def DAY(serial: float) -> int:
    return _ymd(serial)[2]


def _day_seconds(serial: float) -> int | ExcelError:
    """The time of day in ``serial``, rounded to the second as Excel does:
    12:29:59.9996 is 12:30:00."""
    v = float(serial)
    if not 0 <= v <= _LAST_SERIAL:
        return ExcelError.NUM
    return round((v - math.floor(v)) * 86400) % 86400


def HOUR(serial: float) -> int | ExcelError:
    s = _day_seconds(serial)
    return s if isinstance(s, ExcelError) else s // 3600


def MINUTE(serial: float) -> int | ExcelError:
    s = _day_seconds(serial)
    return s if isinstance(s, ExcelError) else s // 60 % 60


def SECOND(serial: float) -> int | ExcelError:
    s = _day_seconds(serial)
    return s if isinstance(s, ExcelError) else s % 60


# WEEKDAY/WEEKNUM return_type -> the weekday (Mon=0..Sun=6) counted as day 1.
_WEEK_START = {1: 6, 2: 0, **{t: (t - 11) % 7 for t in range(11, 18)}}


def _serial_weekday(serial: int) -> int:
    """Mon=0..Sun=6 of an Excel serial; serial 1 is a Sunday.

    From the serial, not a date: below 61 Excel counts its phantom 1900-02-29.
    """
    return (serial + 5) % 7


def WEEKDAY(serial: float, return_type: int = 1) -> int | ExcelError:
    """=WEEKDAY(serial[, type]). Default: Sun=1..Sat=7."""
    if serial < 0:
        return ExcelError.NUM
    py_dow = _serial_weekday(int(serial))
    rt = int(return_type)
    if rt == 3:
        return py_dow  # Mon=0..Sun=6
    first = _WEEK_START.get(rt)
    if first is None:
        return ExcelError.NUM
    return (py_dow - first) % 7 + 1


def _in_date_range(serial: float) -> float | ExcelError:
    return serial if 0 <= serial <= _LAST_SERIAL else ExcelError.NUM


def EDATE(serial: float, months: int) -> float | ExcelError:
    """=EDATE(serial, n) -> serial of date n months later."""
    d = _from_serial(float(serial)).date()
    m = d.month - 1 + int(months)
    y = d.year + m // 12
    m = m % 12 + 1
    last = _last_day(y, m)
    return _in_date_range(_to_serial(_dt.date(y, m, min(d.day, last))))


def EOMONTH(serial: float, months: int) -> float | ExcelError:
    """=EOMONTH(serial, n) -> last day of month n months from serial."""
    d = _from_serial(float(serial)).date()
    m = d.month - 1 + int(months)
    y = d.year + m // 12
    m = m % 12 + 1
    return _in_date_range(_to_serial(_dt.date(y, m, _last_day(y, m))))


def _last_day(y: int, m: int) -> int:
    return calendar.monthrange(y, m)[1]


def DATEDIF(start: float, end: float, unit: str) -> int | ExcelError:
    """=DATEDIF(start, end, "Y"|"M"|"D"). Returns whole units."""
    s = _from_serial(float(start)).date()
    e = _from_serial(float(end)).date()
    if e < s:
        return ExcelError.NUM
    u = str(unit).upper()
    if u == "D":
        return (e - s).days
    # MD and YD measure from the start day/month moved into the end's month/year,
    # rolling over as DATE does, which reproduces Excel's quirks around month ends.
    if u in ("MD", "YD"):
        if u == "MD" and e.day >= s.day:
            return e.day - s.day
        if u == "MD":
            anchor = DATE(e.year, e.month - 1, s.day)
        else:
            y = e.year if (e.month, e.day) >= (s.month, s.day) else e.year - 1
            anchor = DATE(y, s.month, s.day)
        return anchor if isinstance(anchor, ExcelError) else int(_to_serial(e) - anchor)
    if u in ("M", "YM"):
        months = (e.year - s.year) * 12 + (e.month - s.month)
        if e.day < s.day:
            months -= 1
        return months if u == "M" else months % 12
    if u == "Y":
        years = e.year - s.year
        if (e.month, e.day) < (s.month, s.day):
            years -= 1
        return years
    return ExcelError.VALUE


def NETWORKDAYS(start: float, end: float, holidays: Any = None) -> int | ExcelError:
    """=NETWORKDAYS(start, end, [holidays]) -> weekdays between, inclusive."""
    return NETWORKDAYS_INTL(start, end, 1, holidays)


def WORKDAY(start: float, days: int, holidays: Any = None) -> float | ExcelError:
    """=WORKDAY(start, n, [holidays]) -> serial n weekdays after start."""
    return WORKDAY_INTL(start, days, 1, holidays)


# -- Information --


def ISNUMBER(x: Any) -> bool:
    """Excel's ISNUMBER: True for int/float, False for bool, strings, etc."""
    return (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and not (isinstance(x, float) and math.isnan(x))
    )


def ISTEXT(x: Any) -> bool:
    return isinstance(x, str)


def ISBLANK(x: Any) -> bool:
    return x is None


def ISERROR(x: Any) -> bool:
    # The NaN arm is not a stand-in for a lost error code -- a reference now
    # carries the code -- but for the values Excel has no name for: a HYBRID
    # `py.*` function returning float("nan") lands in a cell that renders as
    # `ERROR`, and answering FALSE here would contradict what the cell shows.
    if isinstance(x, ExcelError):
        return True
    return isinstance(x, float) and math.isnan(x)


def ISNA(x: Any) -> bool:
    return x is ExcelError.NA


def ISERR(x: Any) -> bool:
    return ISERROR(x) and not ISNA(x)


def ISLOGICAL(x: Any) -> bool:
    return isinstance(x, bool)


def ISEVEN(x: float) -> bool:
    return int(x) % 2 == 0


def ISODD(x: float) -> bool:
    return int(x) % 2 != 0


def NA() -> ExcelError:
    return ExcelError.NA


def N(x: Any) -> float:
    """=N(value) -> numeric coercion; non-numerics return 0."""
    if isinstance(x, bool):
        return 1.0 if x else 0.0
    if isinstance(x, (int, float)):
        return float(x)
    return 0.0


# -- Multi-criteria aggregates --


def _multi_criteria(
    sum_rng: Vec | None,
    count_only: bool,
    args: tuple[Any, ...],
) -> tuple[list[float], int] | ExcelError:
    """Shared driver for SUMIFS/COUNTIFS/AVERAGEIFS/MAXIFS/MINIFS.

    Returns (matched_values, match_count), or the error at the first matching
    row of ``sum_rng``. For COUNTIFS the values list is just 1.0 per match.
    """
    if len(args) % 2 != 0:
        raise ValueError("criteria args must come in (range, criteria) pairs")
    pairs: list[tuple[Vec, Any]] = [
        (_as_vec(args[i]), _parse_criteria(args[i + 1])) for i in range(0, len(args), 2)
    ]
    # One row per position, as long as the shortest range.
    rows = zip(*[_hits(pred, rng) for rng, pred in pairs], strict=False)
    if count_only:
        matched = [1.0 for row in rows if all(row)]
        tail = min(rng.tail for rng, _ in pairs)
        if tail and all(_matches_blank(pred) for _, pred in pairs):
            matched += [1.0] * tail
        return matched, len(matched)
    if sum_rng is None:
        return [], 0
    nums = _matched_numbers(_as_vec(sum_rng).data, map(all, rows))
    return nums if isinstance(nums, ExcelError) else (nums, len(nums))


def SUMIFS(sum_rng: Vec, *args: Any) -> float | ExcelError:
    """=SUMIFS(sum_rng, crit_rng1, crit1, [crit_rng2, crit2, ...])"""
    res = _multi_criteria(sum_rng, False, args)
    return res if isinstance(res, ExcelError) else sum(res[0])


def COUNTIFS(*args: Any) -> int | ExcelError:
    """=COUNTIFS(crit_rng1, crit1, [crit_rng2, crit2, ...])"""
    res = _multi_criteria(None, True, args)
    return res if isinstance(res, ExcelError) else res[1]


def AVERAGEIFS(avg_rng: Vec, *args: Any) -> float | ExcelError:
    res = _multi_criteria(avg_rng, False, args)
    if isinstance(res, ExcelError):
        return res
    matched, n = res
    if n == 0:
        return ExcelError.DIV0
    return sum(matched) / n


def MAXIFS(max_rng: Vec, *args: Any) -> float | ExcelError:
    res = _multi_criteria(max_rng, False, args)
    if isinstance(res, ExcelError):
        return res
    return max(res[0]) if res[0] else 0.0


def MINIFS(min_rng: Vec, *args: Any) -> float | ExcelError:
    res = _multi_criteria(min_rng, False, args)
    if isinstance(res, ExcelError):
        return res
    return min(res[0]) if res[0] else 0.0


# -- Statistical --


def _vec_data(x: Vec | float) -> list[float]:
    """Numeric-only view of a Vec or scalar. Skips text and bools (Excel rule)."""
    if isinstance(x, Vec):
        return [float(v) for v in x.data if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return []
    return [float(x)]


def _pair_numeric(x: Vec, y: Vec) -> tuple[list[float], list[float]]:
    """Index-aligned numeric-only pairs from two Vecs. Skips a pair if
    either side is non-numeric (Excel rule for paired stats)."""
    a = list(x.data)
    b = list(y.data)
    n = min(len(a), len(b))
    out_a: list[float] = []
    out_b: list[float] = []
    for i in range(n):
        av, bv = a[i], b[i]
        if (
            isinstance(av, (int, float))
            and not isinstance(av, bool)
            and isinstance(bv, (int, float))
            and not isinstance(bv, bool)
        ):
            out_a.append(float(av))
            out_b.append(float(bv))
    return out_a, out_b


def STDEV(*args: Any) -> float | ExcelError:
    """Sample stdev (n-1 divisor)."""
    data = _flatten_numeric(args)
    if len(data) < 2:
        return ExcelError.DIV0
    return statistics.stdev(data)


def STDEVP(*args: Any) -> float | ExcelError:
    """Population stdev (n divisor)."""
    data = _flatten_numeric(args)
    if not data:
        return ExcelError.DIV0
    return statistics.pstdev(data)


def VAR(*args: Any) -> float | ExcelError:
    data = _flatten_numeric(args)
    if len(data) < 2:
        return ExcelError.DIV0
    return statistics.variance(data)


def VARP(*args: Any) -> float | ExcelError:
    data = _flatten_numeric(args)
    if not data:
        return ExcelError.DIV0
    return statistics.pvariance(data)


def CORREL(x: Vec, y: Vec) -> float | ExcelError:
    a, b = _pair_numeric(x, y)
    n = len(a)
    if n < 2:
        return ExcelError.DIV0
    ma, mb = sum(a) / n, sum(b) / n
    cov = sum((a[i] - ma) * (b[i] - mb) for i in range(n))
    var_a = sum((a[i] - ma) ** 2 for i in range(n))
    var_b = sum((b[i] - mb) ** 2 for i in range(n))
    if var_a == 0 or var_b == 0:
        return ExcelError.DIV0
    return cov / math.sqrt(var_a * var_b)


def COVAR(x: Vec, y: Vec) -> float | ExcelError:
    """Population covariance."""
    a, b = _pair_numeric(x, y)
    n = len(a)
    if n == 0:
        return ExcelError.DIV0
    ma, mb = sum(a) / n, sum(b) / n
    return sum((a[i] - ma) * (b[i] - mb) for i in range(n)) / n


def RANK(value: float, rng: Vec, order: int = 0) -> int | ExcelError:
    """=RANK(v, rng[, order]). order=0 (default) descending; non-zero ascending."""
    data = _vec_data(rng)
    if float(value) not in data:
        return ExcelError.NA
    sorted_data = sorted(data, reverse=int(order) == 0)
    return sorted_data.index(float(value)) + 1


def PERCENTILE(rng: Vec, p: float) -> float | ExcelError:
    """Linear-interpolation percentile (Excel PERCENTILE / PERCENTILE.INC)."""
    data = sorted(_vec_data(rng))
    if not data or not 0 <= float(p) <= 1:
        return ExcelError.NUM
    if len(data) == 1:
        return data[0]
    pos = float(p) * (len(data) - 1)
    lo = int(pos)
    frac = pos - lo
    if lo + 1 >= len(data):
        return data[lo]
    return data[lo] + frac * (data[lo + 1] - data[lo])


def QUARTILE(rng: Vec, q: int) -> float | ExcelError:
    return PERCENTILE(rng, int(q) / 4)


def MODE(*args: Any) -> float | ExcelError:
    """Most frequent value. Returns #N/A if no value repeats."""
    data = _flatten_numeric(args)
    counts: dict[float, int] = {}
    for v in data:
        counts[v] = counts.get(v, 0) + 1
    if not counts or max(counts.values()) == 1:
        return ExcelError.NA
    return max(counts, key=lambda k: (counts[k], -data.index(k)))


def GEOMEAN(*args: Any) -> float | ExcelError:
    data = _flatten_numeric(args)
    if not data or any(v <= 0 for v in data):
        return ExcelError.NUM
    return math.exp(sum(math.log(v) for v in data) / len(data))


def HARMEAN(*args: Any) -> float | ExcelError:
    data = _flatten_numeric(args)
    if not data or any(v <= 0 for v in data):
        return ExcelError.NUM
    return len(data) / sum(1 / v for v in data)


# -- Financial --


def PV(rate: float, nper: int, pmt: float, fv: float = 0.0, when: int = 0) -> float:
    """Present value. when=0 (end of period, default), 1 (beginning)."""
    r = float(rate)
    n = float(nper)
    if r == 0:
        return -(float(pmt) * n + float(fv))
    factor = math.pow(1 + r, n)
    pmt_factor = 1 + r * (1 if when else 0)
    return -(float(fv) + float(pmt) * pmt_factor * (factor - 1) / r) / factor


def FV(rate: float, nper: float, pmt: float, pv: float = 0.0, when: int = 0) -> float | ExcelError:
    r = float(rate)
    n = float(nper)
    if r == 0:
        return -(float(pv) + float(pmt) * n)
    if r == -1 and n < 0:
        return ExcelError.DIV0  # 0 ** negative, as Excel
    factor = math.pow(1 + r, n)
    pmt_factor = 1 + r * (1 if when else 0)
    return -(float(pv) * factor + float(pmt) * pmt_factor * (factor - 1) / r)


def PMT(rate: float, nper: float, pv: float, fv: float = 0.0, when: int = 0) -> float | ExcelError:
    """Excel gives #NUM! for nper == 0 and for rate <= -1."""
    r = float(rate)
    n = float(nper)
    if n == 0 or r <= -1:
        return ExcelError.NUM
    if r == 0:
        return -(float(pv) + float(fv)) / n
    factor = math.pow(1 + r, n)
    pmt_factor = 1 + r * (1 if when else 0)
    res = -(float(pv) * factor + float(fv)) * r / (pmt_factor * (factor - 1))
    return res if math.isfinite(res) else ExcelError.NUM


def NPER(rate: float, pmt: float, pv: float, fv: float = 0.0, when: int = 0) -> float | ExcelError:
    r = float(rate)
    if r == 0:
        if float(pmt) == 0:
            return ExcelError.NUM
        return -(float(pv) + float(fv)) / float(pmt)
    pmt_factor = float(pmt) * (1 + r * (1 if when else 0))
    try:
        num = pmt_factor - float(fv) * r
        den = float(pv) * r + pmt_factor
        if num / den <= 0:
            return ExcelError.NUM
        return math.log(num / den) / math.log(1 + r)
    except (ValueError, ZeroDivisionError):
        return ExcelError.NUM


def RATE(
    nper: int, pmt: float, pv: float, fv: float = 0.0, when: int = 0, guess: float = 0.1
) -> float | ExcelError:
    """Newton's method on the periodic-cashflow equation."""
    n = float(nper)
    r = float(guess)
    if r <= -1:
        return ExcelError.VALUE  # Excel: a guess of -1 or less, unlike a later step
    for _ in range(100):
        if r <= -1:
            return ExcelError.NUM
        factor = math.pow(1 + r, n)
        pmt_factor = 1 + r * (1 if when else 0)
        r_safe = r if r else 1e-12
        f = float(pv) * factor + float(pmt) * pmt_factor * (factor - 1) / r_safe + float(fv)
        # Numerical derivative.
        dr = max(abs(r) * 1e-6, 1e-9)
        factor2 = math.pow(1 + r + dr, n)
        pmt_factor2 = 1 + (r + dr) * (1 if when else 0)
        r2_safe = (r + dr) if (r + dr) else 1e-12
        f2 = float(pv) * factor2 + float(pmt) * pmt_factor2 * (factor2 - 1) / r2_safe + float(fv)
        deriv = (f2 - f) / dr
        if deriv == 0:
            return ExcelError.NUM
        new_r = r - f / deriv
        if abs(new_r - r) < 1e-10:
            return new_r if new_r > -1 else ExcelError.NUM  # no rate <= -1, as Excel
        r = new_r
    return ExcelError.NUM


def NPV(rate: float, *cashflows: Any) -> float:
    flows: list[float] = []
    for c in cashflows:
        if isinstance(c, Vec):
            flows.extend(_vec_data(c))
        elif isinstance(c, (int, float)) and not isinstance(c, bool):
            flows.append(float(c))
    r = float(rate)
    return sum(cf / (1 + r) ** (i + 1) for i, cf in enumerate(flows))


def _npv1(r: float, flows: list[float]) -> float:
    return sum(cf / (1 + r) ** (i + 1) for i, cf in enumerate(flows))


def _irr_newton(flows: list[float], r: float) -> float | None:
    """Newton on NPV from ``r``; None when it fails or lands on a rate <= -1."""
    for _ in range(50):
        try:
            f = _npv1(r, flows)
            df = sum(-cf * (i + 1) / (1 + r) ** (i + 2) for i, cf in enumerate(flows))
            new_r = r - f / df
        except (ZeroDivisionError, OverflowError):
            return None
        if not math.isfinite(new_r):
            return None
        if abs(new_r - r) < 1e-10:
            return new_r if new_r > -1 else None
        r = new_r
    return None


def IRR(values: Vec, guess: float = 0.1) -> float | ExcelError:
    """Newton from ``guess``, then bisection on (-1, 100], then Newton from
    200 and -2 (IronCalc's scheme, which tracks Excel's roots)."""
    flows = _vec_data(values)
    g = float(guess)
    if g <= -1:
        return ExcelError.VALUE
    if all(cf >= 0 for cf in flows) or all(cf <= 0 for cf in flows):
        return ExcelError.NUM
    r = _irr_newton(flows, g)
    if r is not None:
        return r
    x1, x2 = -0.99999, 100.0
    f1, f2 = _npv1(x1, flows), _npv1(x2, flows)
    if f1 * f2 > 0:
        for start in (200.0, -2.0):
            r = _irr_newton(flows, start)
            if r is not None:
                return r
        return ExcelError.NUM
    rtb, dx = (x1, x2 - x1) if f1 < 0 else (x2, x1 - x2)
    for _ in range(49):
        dx *= 0.5
        mid = rtb + dx
        fm = _npv1(mid, flows)
        if fm <= 0:
            rtb = mid
        if abs(fm) < 1e-10 or abs(dx) < 1e-10:
            polished = _irr_newton(flows, mid)  # bisection alone leaves residues ~1e-8
            return polished if polished is not None and abs(polished - mid) < 1e-6 else mid
    return ExcelError.NUM


def IPMT(
    rate: float, period: float, nper: float, pv: float, fv: float = 0.0, when: int = 0
) -> float | ExcelError:
    """Interest portion of period n's payment; ``period`` may be fractional.

    Excel sign convention: the result is negative when paying interest
    on a positive ``pv`` (a loan).
    """
    r, per, start = float(rate), float(period), bool(when)
    pay = PMT(r, nper, pv, fv, when)
    if isinstance(pay, ExcelError):
        return pay
    if per < 1 or per >= float(nper) + 1:
        return ExcelError.NUM
    if per == 1 and start:
        return 0.0
    # Balance after per-1 (end) or per-2 (start) payments, times the rate.
    bal = FV(r, per - 2 if start else per - 1, pay, pv, when)
    if isinstance(bal, ExcelError):
        return bal
    return (bal - pay if start else bal) * r


def PPMT(
    rate: float, period: float, nper: float, pv: float, fv: float = 0.0, when: int = 0
) -> float | ExcelError:
    """Principal portion of period n's payment."""
    ip = IPMT(rate, period, nper, pv, fv, when)
    if isinstance(ip, ExcelError):
        return ip
    pay = PMT(rate, nper, pv, fv, when)
    return pay if isinstance(pay, ExcelError) else pay - ip


# -- Financial (Tier 4) --


def SLN(cost: float, salvage: float, life: float) -> float | ExcelError:
    """=SLN(cost, salvage, life). Straight-line depreciation per period."""
    n = float(life)
    if n == 0:
        return ExcelError.DIV0  # Excel's saved value (IronCalc SLN_SYD.xlsx)
    return (float(cost) - float(salvage)) / n


def SYD(cost: float, salvage: float, life: float, period: float) -> float | ExcelError:
    """=SYD(cost, salvage, life, period). Sum-of-years-digits for one period."""
    c, s, n, p = float(cost), float(salvage), float(life), float(period)
    if n <= 0 or p <= 0 or p > n:
        return ExcelError.NUM
    return (c - s) * (n - p + 1) * 2 / (n * (n + 1))


def DB(cost: float, salvage: float, life: int, period: int, month: int = 12) -> float | ExcelError:
    """=DB(cost, salvage, life, period, [month]).

    Fixed-declining-balance for a single period. Excel rounds the rate
    to 3 decimals. ``month`` (default 12) prorates the first and final
    partial periods.
    """
    c, s = float(cost), float(salvage)
    n, p, m = float(life), int(period), int(month)
    if c < 0 or s < 0 or n <= 0 or p <= 0 or p > n + 1 or m < 1 or m > 12:
        return ExcelError.NUM
    if c == 0:
        return 0.0  # Excel, rather than dividing by a zero cost
    # The rate uses the fractional life; the period is truncated.
    rate = 1.0 if s == 0 else round(1 - (s / c) ** (1 / n), 3)
    if p == 1:
        return c * rate * m / 12
    accum = c * rate * m / 12
    for _ in range(2, p):
        accum += (c - accum) * rate
    if p > n:
        return (c - accum) * rate * (12 - m) / 12
    return (c - accum) * rate


def DDB(
    cost: float, salvage: float, life: float, period: float, factor: float = 2.0
) -> float | ExcelError:
    """=DDB(cost, salvage, life, period, [factor]).

    Double-declining-balance for one period. Default factor is 2.
    Never depreciates below salvage.
    """
    c, s, n = float(cost), float(salvage), float(life)
    p, f = float(period), float(factor)
    if c < 0 or s < 0 or n <= 0 or p < 1 or p > n or f <= 0:
        return ExcelError.NUM
    # Closed form (as LibreOffice), which also covers a fractional period.
    rate = min(f / n, 1.0)
    old = (c if p == 1 else 0.0) if rate == 1 else c * (1 - rate) ** (p - 1)
    new = c * (1 - rate) ** p
    return max(old - s if new < s else old - new, 0.0)


def VDB(
    cost: float,
    salvage: float,
    life: float,
    start_period: float,
    end_period: float,
    factor: float = 2.0,
    no_switch: Any = False,
) -> float | ExcelError:
    """=VDB(cost, salvage, life, start, end, [factor], [no_switch]).

    Total depreciation between integer ``start`` and ``end`` periods.
    Switches to straight-line when SL exceeds DDB unless ``no_switch``.
    Fractional start/end periods are not supported (returns #NUM!).
    """
    c, s, n = float(cost), float(salvage), float(life)
    a, b, f = float(start_period), float(end_period), float(factor)
    if c < 0 or s < 0 or n <= 0 or a < 0 or b > n or a > b or f <= 0:
        return ExcelError.NUM
    if a != int(a) or b != int(b):
        return ExcelError.NUM
    ai, bi = int(a), int(b)
    book = c
    total = 0.0
    use_sl = False
    sl_d = 0.0
    for i in range(1, int(math.ceil(n)) + 1):
        if use_sl:
            d = sl_d
        else:
            ddb_d = book * f / n
            remaining = n - i + 1
            sl_d = (book - s) / remaining if remaining > 0 else 0.0
            if not bool(no_switch) and sl_d > ddb_d:
                use_sl = True
                d = sl_d
            else:
                d = min(ddb_d, max(book - s, 0.0))
        if ai < i <= bi:
            total += d
        book -= d
        if book <= s:
            break
    return total


def EFFECT(nominal_rate: float, npery: int) -> float | ExcelError:
    """=EFFECT(nominal_rate, npery). Effective annual rate."""
    if isinstance(nominal_rate, bool) or isinstance(npery, bool):
        return ExcelError.VALUE  # Excel rejects logicals here
    n = int(npery)
    nr = float(nominal_rate)
    if n < 1 or nr <= 0:
        return ExcelError.NUM
    return (1 + nr / n) ** n - 1


def NOMINAL(effect_rate: float, npery: int) -> float | ExcelError:
    """=NOMINAL(effect_rate, npery). Nominal annual rate from effective."""
    if isinstance(effect_rate, bool) or isinstance(npery, bool):
        return ExcelError.VALUE  # Excel rejects logicals here
    n = int(npery)
    e = float(effect_rate)
    if n < 1 or e <= 0:
        return ExcelError.NUM
    return float(n * ((1 + e) ** (1 / n) - 1))


def _cum_pmt(fn: Any, args: tuple[Any, ...]) -> float | ExcelError:
    """Shared CUMIPMT/CUMPRINC: sum ``fn`` over periods ceil(start)..trunc(end)."""
    if any(isinstance(a, bool) for a in args):
        return ExcelError.VALUE  # Excel rejects logicals here
    rate, nper, pv, start, end, when = (float(a) for a in args)
    if when not in (0, 1):
        return ExcelError.NUM
    s, e = math.ceil(start), math.trunc(end)
    if s > e or rate <= 0 or nper <= 0 or pv <= 0 or s < 1:
        return ExcelError.NUM
    total = 0.0
    for p in range(s, e + 1):
        v = fn(rate, p, nper, pv, 0.0, when)
        if isinstance(v, ExcelError):
            return v
        total += v
    return total


def CUMIPMT(
    rate: float, nper: float, pv: float, start_period: float, end_period: float, when: int = 0
) -> float | ExcelError:
    """=CUMIPMT(rate, nper, pv, start, end, type). Sum of IPMT over [start, end]."""
    return _cum_pmt(IPMT, (rate, nper, pv, start_period, end_period, when))


def CUMPRINC(
    rate: float, nper: float, pv: float, start_period: float, end_period: float, when: int = 0
) -> float | ExcelError:
    """=CUMPRINC(rate, nper, pv, start, end, type). Sum of PPMT over [start, end]."""
    return _cum_pmt(PPMT, (rate, nper, pv, start_period, end_period, when))


def MIRR(values: Vec, finance_rate: float, reinvest_rate: float) -> float | ExcelError:
    """=MIRR(values, finance_rate, reinvest_rate).

    Modified internal rate of return: borrowing cost on negative flows,
    reinvestment rate on positive flows. Rates <= -1 are accepted, as in Excel.
    """
    flows = _vec_data(values)
    n = len(flows)
    fr, rr = float(finance_rate), float(reinvest_rate)
    neg_idx = [i for i, cf in enumerate(flows) if cf < 0]
    if not neg_idx:
        return ExcelError.DIV0
    pos = [cf if cf >= 0 else 0.0 for cf in flows]
    neg = [cf if cf < 0 else 0.0 for cf in flows]
    try:
        # FV of the positive flows at the end; a rate of -1 leaves only the last.
        top = pos[-1] if rr == -1 else -_npv1(rr, pos) * (1 + rr) ** n
        # PV of the negative flows; with a rate of -1 it is finite only if the
        # sole negative flow is the first.
        if fr == -1:
            bottom = neg[0] if neg_idx[-1] == 0 else math.inf
        else:
            bottom = _npv1(fr, neg) * (1 + fr)
        res = math.pow(top / bottom, 1 / (n - 1)) - 1
    except ZeroDivisionError:
        return ExcelError.DIV0
    except (ValueError, OverflowError):
        return ExcelError.NUM
    if math.isinf(res):
        return ExcelError.DIV0
    return res if not math.isnan(res) else ExcelError.NUM


_MAX_SERIAL = 2958465  # 9999-12-31


def _x_series(v: Any, empty: float | ExcelError, text_err: ExcelError) -> list[float] | ExcelError:
    """Numbers of an XNPV/XIRR argument; blanks become ``empty``, text and
    logicals ``text_err``."""
    data = list(v.data) + [None] * v.tail if isinstance(v, Vec) else [v]
    out: list[float] = []
    for x in data:
        if isinstance(x, ExcelError):
            return x
        if x is None:
            if isinstance(empty, ExcelError):
                return empty
            out.append(empty)
        elif isinstance(x, bool) or not isinstance(x, (int, float)):
            return text_err
        else:
            out.append(float(x))
    return out


def _x_args(
    values: Any, dates: Any, empty: float | ExcelError, val_err: ExcelError, date_err: ExcelError
) -> tuple[list[float], list[float]] | ExcelError:
    """Validated (cashflows, floored dates) shared by XNPV and XIRR."""
    cfs = _x_series(values, empty, val_err)
    if isinstance(cfs, ExcelError):
        return cfs
    ds = _x_series(dates, empty, date_err)
    if isinstance(ds, ExcelError):
        return ds
    ds = [math.floor(d) for d in ds]
    if not cfs or len(cfs) != len(ds):
        return ExcelError.NUM
    if any(d < 0 or d > _MAX_SERIAL or d < ds[0] for d in ds):
        return ExcelError.NUM
    return cfs, ds


def _xnpv(r: float, cfs: list[float], ds: list[float]) -> float:
    return cfs[0] + sum(
        float(cf / (1 + r) ** ((d - ds[0]) / 365.0)) for cf, d in zip(cfs[1:], ds[1:], strict=True)
    )


def XNPV(rate: float, values: Vec, dates: Vec) -> float | ExcelError:
    """=XNPV(rate, values, dates). Net present value with arbitrary dates.

    Dates are Excel date serials, truncated. Year fraction uses a 365-day basis.
    Excel rejects blank cells and negative rates with #NUM!.
    """
    t = _x_args(values, dates, ExcelError.NUM, ExcelError.NUM, ExcelError.VALUE)
    if isinstance(t, ExcelError):
        return t
    r = float(rate)
    if r < 0:
        return ExcelError.NUM
    try:
        res = _xnpv(r, *t)
    except (ZeroDivisionError, OverflowError):
        return ExcelError.NUM
    return res if math.isfinite(res) else ExcelError.NUM


def _xirr_newton(cfs: list[float], ds: list[float], r: float) -> float | None:
    for _ in range(100):
        try:
            f = _xnpv(r, cfs, ds)
            df = -sum(
                cf * (d - ds[0]) / 365.0 / (1 + r) ** ((d - ds[0]) / 365.0 + 1)
                for cf, d in zip(cfs[1:], ds[1:], strict=True)
            )
            new_r = r - f / df
        except (ZeroDivisionError, OverflowError, ValueError, TypeError):
            return None
        if not isinstance(new_r, float) or not math.isfinite(new_r):
            return None
        if abs(new_r - r) < 1e-7:
            return new_r
        r = new_r
    return None


def XIRR(values: Vec, dates: Vec, guess: float = 0.1) -> float | ExcelError:
    """=XIRR(values, dates, [guess]). IRR for irregularly-spaced cashflows.

    Newton from ``guess``, then bisection on (-1, 100], then Newton from 200
    (IronCalc's scheme). Blank cells count as 0; text is #VALUE!.
    """
    t = _x_args(values, dates, 0.0, ExcelError.VALUE, ExcelError.VALUE)
    if isinstance(t, ExcelError):
        return t
    cfs, ds = t
    g = float(guess)
    if g <= -1:
        return ExcelError.VALUE
    if all(cf >= 0 for cf in cfs) or all(cf <= 0 for cf in cfs):
        return ExcelError.NUM
    r = _xirr_newton(cfs, ds, g)
    if r is not None:
        return r
    x1, x2 = -0.9999, 100.0
    try:
        f1, f2 = _xnpv(x1, cfs, ds), _xnpv(x2, cfs, ds)
    except (ZeroDivisionError, OverflowError):
        return ExcelError.NUM
    if f1 * f2 > 0:
        r = _xirr_newton(cfs, ds, 200.0)
        return r if r is not None else ExcelError.NUM
    rtb, dx = (x1, x2 - x1) if f1 < 0 else (x2, x1 - x2)
    for _ in range(49):
        dx *= 0.5
        mid = rtb + dx
        fm = _xnpv(mid, cfs, ds)
        if fm <= 0:
            rtb = mid
        if abs(fm) < 1e-8 or abs(dx) < 1e-8:
            return mid
    return ExcelError.NUM


# -- Math (Tier 2) --


def _to_multiple(x: float, sig: float, mode: str) -> float | ExcelError:
    """Round ``x`` to a multiple of ``sig``: shared by CEILING/FLOOR/MROUND.
    A positive ``x`` with a negative ``sig`` is #NUM!, as in Excel."""
    x, sig = float(x), float(sig)
    if sig == 0:
        return 0.0
    if x > 0 and sig < 0:
        return ExcelError.NUM
    ratio = x / sig
    if not math.isfinite(ratio):
        return ExcelError.NUM  # as Excel, when the quotient overflows
    if abs(ratio) >= 1e15:
        return x  # at 15 significant digits x is already a multiple
    q = float(_snap(x / sig).quantize(Decimal(1), rounding=mode))
    return float(_snap(q * sig))


def CEILING(x: float, significance: float = 1.0) -> float | ExcelError:
    return _to_multiple(x, significance, ROUND_CEILING)


def FLOOR(x: float, significance: float = 1.0) -> float | ExcelError:
    if float(significance) == 0 and float(x) != 0:
        return ExcelError.DIV0  # CEILING gives 0 here; FLOOR does not
    return _to_multiple(x, significance, ROUND_FLOOR)


def MROUND(x: float, multiple: float) -> float | ExcelError:
    if isinstance(x, bool) or isinstance(multiple, bool):
        return ExcelError.VALUE  # Excel rejects a bool here, unlike ROUND
    if float(x) * float(multiple) < 0:
        return ExcelError.NUM
    return _to_multiple(x, multiple, ROUND_HALF_UP)


def ODD(x: float) -> int:
    """Round away from zero to nearest odd integer."""
    n = int(math.ceil(abs(float(x))))
    if n % 2 == 0:
        n += 1
    return n if x >= 0 else -n


def EVEN(x: float) -> int:
    """Round away from zero to nearest even integer."""
    n = int(math.ceil(abs(float(x))))
    if n % 2 != 0:
        n += 1
    return n if x >= 0 else -n


def FACT(n: int) -> int | ExcelError:
    n = int(n)
    if n < 0 or n > 170:  # 171! exceeds a double
        return ExcelError.NUM
    return math.factorial(n)


def _gcd_operands(args: tuple[Any, ...]) -> list[int] | ExcelError:
    """GCD/LCM operands, truncated. Excel: below 0 or at 2^53 and above is #NUM!.

    Text converts or is #VALUE!, a bool is #VALUE!, a blank in a range is 0 and a
    blank direct reference is skipped; no operand at all is #VALUE!.
    """
    nums: list[int] = []
    for a in args:
        is_vec = isinstance(a, Vec)
        for v in a.data if is_vec else (a,):
            if v is None:
                if not is_vec:
                    continue
                v = 0.0
            elif isinstance(v, bool):
                return ExcelError.VALUE
            elif isinstance(v, str):
                v = _to_number(v)
                if isinstance(v, ExcelError):
                    return v
            if not isinstance(v, (int, float)):
                return ExcelError.VALUE
            if v < 0 or v >= 2**53:
                return ExcelError.NUM
            nums.append(int(v))
    return nums if nums else ExcelError.VALUE


def GCD(*args: Any) -> int | ExcelError:
    nums = _gcd_operands(args)
    if isinstance(nums, ExcelError):
        return nums
    return math.gcd(*nums)


def LCM(*args: Any) -> int | ExcelError:
    nums = _gcd_operands(args)
    if isinstance(nums, ExcelError):
        return nums
    r = math.lcm(*nums)
    return ExcelError.NUM if r >= 2**53 else r


def TRUNC(x: float, n: int = 0) -> float:
    """Truncate toward zero to n decimal places."""
    return _round_dec(x, n, ROUND_DOWN)


# -- Logical (Tier 2) --


def IFS(*args: Any) -> Any:
    """=IFS(cond1, val1, cond2, val2, ...). Returns first matching value."""
    if len(args) % 2 != 0:
        return ExcelError.NA
    for i in range(0, len(args), 2):
        if args[i]:
            return args[i + 1]
    return ExcelError.NA


def SWITCH(value: Any, *args: Any) -> Any:
    """=SWITCH(value, match1, result1, ..., [default]). Text matches ignore case."""
    pairs = len(args) // 2
    for i in range(pairs):
        if _exact_match(value, args[2 * i], wildcards=False):
            return args[2 * i + 1]
    if len(args) % 2 == 1:
        return args[-1]
    return ExcelError.NA


def IFNA(value: Any, fallback: Any) -> Any:
    if value is ExcelError.NA:
        return fallback
    return value


def XOR(*args: Any) -> bool | ExcelError:
    """Logical XOR: True iff an odd number of the logical values are TRUE."""
    vals = _logicals(args)
    return vals if isinstance(vals, ExcelError) else sum(vals) % 2 == 1


# -- Reference (Tier 2 subset) --


def CHOOSE(index: int, *args: Any) -> Any:
    """=CHOOSE(2, "a", "b", "c") -> "b". 1-indexed."""
    i = int(index) - 1
    if 0 <= i < len(args):
        return args[i]
    return ExcelError.VALUE


# Raw-args functions: receive Env + raw AST nodes from the evaluator.
# Names must be listed in `formula.evaluator.RAW_ARG_FUNCS`.


def _ref_arg(env: Any, node: Any) -> Reference | ExcelError:
    """``node`` as a Reference; an error it evaluates to; else #VALUE!."""
    ref = env.resolve_ref(node)
    v = ref if ref is not None else env.ref_or_value(node)
    return v if isinstance(v, (Reference, ExcelError)) else ExcelError.VALUE


def ROW(env: Any, *args: Any) -> int | Vec | ExcelError:
    """=ROW() -> current cell's 1-based row.
    =ROW(A5) -> 5. =ROW(B2:B7) -> {2;3;...;7}, one per row of the range.
    Accepts a reference-producing call too, e.g. =ROW(OFFSET(A1,3,0))."""
    if not args:
        if env.current_cell is None:
            return ExcelError.VALUE
        return int(env.current_cell[1]) + 1
    ref = _ref_arg(env, args[0])
    if not isinstance(ref, Reference):
        return ref
    r1, r2 = int(ref.r1), int(ref.r2)
    if r2 == r1:
        return r1 + 1
    return Vec([float(r + 1) for r in range(r1, min(r2, r1 + MAX_ARRAY_CELLS - 1) + 1)], cols=1)


def COLUMN(env: Any, *args: Any) -> int | Vec | ExcelError:
    """=COLUMN() -> current cell's 1-based column.
    =COLUMN(A5) -> 1. =COLUMN(B2:D7) -> {2,3,4}, one per column of the range."""
    if not args:
        if env.current_cell is None:
            return ExcelError.VALUE
        return int(env.current_cell[0]) + 1
    ref = _ref_arg(env, args[0])
    if not isinstance(ref, Reference):
        return ref
    c1, c2 = int(ref.c1), int(ref.c2)
    if c2 == c1:
        return c1 + 1
    return Vec([float(c + 1) for c in range(c1, c2 + 1)], cols=c2 - c1 + 1)


def _ref_shape(env: Any, args: tuple[Any, ...]) -> tuple[int, int] | ExcelError:
    """(rows, cols) of the one reference or array in ``args``; a scalar is 1x1."""
    if len(args) != 1:
        return ExcelError.VALUE
    v = env.ref_or_value(args[0])
    if isinstance(v, Reference):
        return v.r2 - v.r1 + 1, v.c2 - v.c1 + 1
    if isinstance(v, ExcelError):
        return v
    if not isinstance(v, Vec):
        return 1, 1
    # A whole-column array is trimmed to the used rows; its shape is the column's.
    return v.full or (v.fill_to[0] if v.fill_to else v.shape)


def ROWS(env: Any, *args: Any) -> int | ExcelError:
    """=ROWS(A1:B10) -> 10. =ROWS(OFFSET(A1,0,0,5,1)) -> 5. =ROWS(FILTER(...)) counts rows."""
    shape = _ref_shape(env, args)
    return shape if isinstance(shape, ExcelError) else shape[0]


def COLUMNS(env: Any, *args: Any) -> int | ExcelError:
    """=COLUMNS(A1:C10) -> 3. =COLUMNS({1,2,3}) -> 3."""
    shape = _ref_shape(env, args)
    return shape if isinstance(shape, ExcelError) else shape[1]


def _offset_int(v: Any) -> int | ExcelError:
    """Coerce an OFFSET numeric argument to an int (Excel truncates)."""
    if isinstance(v, ExcelError):
        return v
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, Vec):
        return _offset_int(v.data[0]) if v.data else ExcelError.VALUE
    if isinstance(v, str):
        try:
            return int(float(v))
        except ValueError:
            return ExcelError.VALUE
    if v is None:
        return 0
    return ExcelError.VALUE


def OFFSET(env: Any, *args: Any) -> Any:
    """=OFFSET(reference, rows, cols, [height], [width]) -> a reference
    shifted from `reference` by (rows, cols), sized [height]x[width]
    (defaulting to the base reference's size). Returns a reference, which
    an enclosing function materialises (e.g. =SUM(OFFSET(A1,0,0,10,1)))."""
    from ..engine import NCOL, NROW
    from ..formula.evaluator import Reference

    if not 3 <= len(args) <= 5:
        return ExcelError.VALUE
    base = env.resolve_ref(args[0])
    if base is None:
        return ExcelError.REF
    rows = _offset_int(env.eval_node(args[1]))
    cols = _offset_int(env.eval_node(args[2]))
    if isinstance(rows, ExcelError):
        return rows
    if isinstance(cols, ExcelError):
        return cols
    height = base.r2 - base.r1 + 1
    width = base.c2 - base.c1 + 1
    sizes = [height, width]
    for k in (0, 1):
        if len(args) > 3 + k:
            raw = env.eval_node(args[3 + k])
            n = _offset_int(raw)
            if isinstance(n, ExcelError):
                return n
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                if raw < 0:
                    return ExcelError.VALUE  # Excel: a negative height or width
                if 0 < raw < 1:
                    n = 1  # Excel: a fraction below 1 rounds up to 1
            sizes[k] = n
    height, width = sizes
    if height <= 0 or width <= 0:
        return ExcelError.REF
    r1 = base.r1 + rows
    c1 = base.c1 + cols
    r2 = r1 + height - 1
    c2 = c1 + width - 1
    if r1 < 0 or c1 < 0 or r2 >= NROW or c2 >= NCOL:
        return ExcelError.REF
    return Reference(c1, r1, c2, r2, base.sheet)


# `R2C3`, `R[1]C[-1]`, `RC`, `R2`, `C[1]`: an R1C1 cell, row or column; each
# part absolute, relative or bare (the formula's own row or column).
_R1C1_RE = re.compile(
    r"(?:(R)(?:(\d+)|\[(-?\d+)\])?)?(?:(C)(?:(\d+)|\[(-?\d+)\])?)?", re.IGNORECASE
)


def _r1c1_cell(text: str, here: tuple[int, int]) -> tuple[int | None, int | None] | None:
    """(col, row) of an R1C1 part; None for a part it leaves out (whole row or column)."""
    from ..engine import NCOL, NROW

    m = _R1C1_RE.fullmatch(text)
    if m is None or not text:
        return None
    r_tag, r_abs, r_rel, c_tag, c_abs, c_rel = m.groups()

    def axis(tag: Any, absolute: Any, rel: Any, cur: int, size: int) -> int | None:
        if not tag:
            return None
        if absolute:
            return int(absolute) - 1
        if abs(int(rel or 0)) >= size:
            return -1  # out of range: the caller gives #REF!
        return (cur + int(rel or 0)) % size  # Excel: relative offsets wrap around the sheet

    r = axis(r_tag, r_abs, r_rel, here[1], NROW)
    c = axis(c_tag, c_abs, c_rel, here[0], NCOL)
    return c, r


def INDIRECT(env: Any, *args: Any) -> Any:
    """=INDIRECT(ref_text, [a1]) -> the reference named by the text, A1 style
    (`"Sheet2!B3"`, `"A:A"`, a defined name) or R1C1 style when ``a1`` is FALSE.
    The cell is volatile (`deps.DYNAMIC_REF_FUNCS`), so it reads current values."""
    from ..engine import NCOL, NROW
    from ..formula.ast_nodes import CellRef, Name, RangeRef
    from ..formula.errors import FormulaError
    from ..formula.evaluator import Reference, _deref
    from ..formula.parser import parse

    if not 1 <= len(args) <= 2:
        return ExcelError.VALUE
    text = _deref(env.eval_node(args[0]), env)
    a1 = _deref(env.eval_node(args[1]), env) if len(args) == 2 else True
    if isinstance(text, ExcelError):
        return text
    if isinstance(a1, ExcelError):
        return a1
    if isinstance(a1, str):
        if a1.upper() not in ("TRUE", "FALSE"):
            return ExcelError.VALUE
        a1 = a1.upper() == "TRUE"
    if not isinstance(text, str) or not text.strip():
        return ExcelError.REF
    text = text.strip()
    if a1:
        try:
            node = parse(text)
        except FormulaError:
            return ExcelError.REF
        ref = env.resolve_ref(node) if isinstance(node, (CellRef, RangeRef, Name)) else None
    else:
        sheet, _, body = text.rpartition("!")
        if len(sheet) >= 2 and sheet[0] == sheet[-1] == "'":
            sheet = sheet[1:-1].replace("''", "'")
        here = env.current_cell or (0, 0)
        ends = [_r1c1_cell(part, here) for part in body.split(":")]
        if not 1 <= len(ends) <= 2 or any(e is None for e in ends):
            return ExcelError.REF
        (c1, r1), (c2, r2) = ends[0], ends[-1]  # type: ignore[misc]
        if (c1 is None) != (c2 is None) or (r1 is None) != (r2 is None):
            return ExcelError.REF
        if c1 is None or c2 is None:
            c1, c2 = 0, NCOL - 1  # whole rows
        if r1 is None or r2 is None:
            r1, r2 = 0, NROW - 1  # whole columns
        ref = Reference(min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2), sheet or None)
    if ref is None or min(ref.c1, ref.r1) < 0 or ref.c2 >= NCOL or ref.r2 >= NROW:
        return ExcelError.REF
    names = [n.casefold() for n in env.sheet_names()]
    if ref.sheet is not None and names and ref.sheet.casefold() not in names:
        return ExcelError.REF  # a sheet the workbook does not have
    return ref


def _sheet_number(env: Any, name: str | None) -> int | ExcelError:
    """1-based position of sheet ``name`` (the formula's own for None), or #N/A."""
    names = [n.casefold() for n in env.sheet_names()]
    target = (name if name is not None else env.current_sheet or "").casefold()
    return names.index(target) + 1 if target in names else ExcelError.NA


def SHEET(env: Any, *args: Any) -> int | ExcelError:
    """=SHEET([value]) -> the sheet number of a reference, of a sheet named
    by text, or of the formula's own sheet."""
    from ..formula.ast_nodes import Ref3D
    from ..formula.evaluator import Reference

    if len(args) > 1:
        return ExcelError.VALUE
    if not args:
        return _sheet_number(env, None)
    if isinstance(args[0], Ref3D):
        return _sheet_number(env, args[0].first)
    v = env.ref_or_value(args[0])
    if isinstance(v, Reference):
        return _sheet_number(env, v.sheet)
    if isinstance(v, ExcelError):
        return v
    return _sheet_number(env, v) if isinstance(v, str) else ExcelError.NA


def SHEETS(env: Any, *args: Any) -> int | ExcelError:
    """=SHEETS([reference]) -> sheets a 3D reference spans, 1 for any other
    reference, or every sheet in the workbook."""
    from ..formula.ast_nodes import Ref3D

    if len(args) > 1:
        return ExcelError.VALUE
    if not args:
        return len(env.sheet_names())
    node = args[0]
    if isinstance(node, Ref3D):
        span = env.sheet_span(node.first, node.last)
        return ExcelError.REF if span is None else len(span)
    ref = env.resolve_ref(node)
    if ref is None:
        return ExcelError.VALUE
    return 1 if isinstance(_sheet_number(env, ref.sheet), int) else ExcelError.REF


def _clamp_ref(env: Any, ref: Any) -> Any:
    """``ref`` cut at the workbook's used extent; past it every cell is blank."""
    from ..formula.evaluator import Reference

    ext = env.extent()
    if ext is None:
        return ref
    c2, r2 = min(ref.c2, max(ref.c1, ext[0])), min(ref.r2, max(ref.r1, ext[1]))
    return Reference(ref.c1, ref.r1, c2, r2, ref.sheet)


# SUBTOTAL function numbers: 1-11, which skip rows a filter hid, and 101-111,
# which skip every hidden row.
_SUBTOTAL_FUNCS = {
    1: "AVERAGE",
    2: "COUNT",
    3: "COUNTA",
    4: "MAX",
    5: "MIN",
    6: "PRODUCT",
    7: "STDEV",
    8: "STDEVP",
    9: "SUM",
    10: "VAR",
    11: "VARP",
}


def SUBTOTAL(env: Any, *args: Any) -> Any:
    """=SUBTOTAL(function_num, ref1, ...): an aggregate of the references that
    leaves out cells which are themselves SUBTOTAL or AGGREGATE formulas."""
    from ..formula.evaluator import _deref

    if len(args) < 2:
        return ExcelError.VALUE
    num = _deref(env.eval_node(args[0]), env)
    if isinstance(num, ExcelError):
        return num
    try:
        code = int(float(num))
    except (TypeError, ValueError):
        return ExcelError.VALUE
    name = _SUBTOTAL_FUNCS.get(code - 100 if code > 100 else code)
    if name is None:
        return ExcelError.VALUE
    values = _total_values(env, args[1:], skip_totals=True, skip=1 if code > 100 else 2)
    err = _total_error(name, values)
    if err is not None:
        return err
    fn = env.lookup_func(name)
    return fn(Vec(values)) if fn is not None else ExcelError.NAME


def _total_error(name: str, values: list[Any]) -> ExcelError | None:
    """The first error among ``values``; COUNT and COUNTA take errors as values."""
    if name in ("COUNT", "COUNTA"):
        return None
    return next((v for v in values if isinstance(v, ExcelError)), None)


def _total_values(env: Any, nodes: Any, *, skip_totals: bool, skip: int = 0) -> list[Any]:
    """The values of SUBTOTAL's or AGGREGATE's arguments, leaving out cells
    that are themselves such totals when ``skip_totals``. A reference's
    hidden rows are left out too when ``skip`` is 1, and only the rows a
    filter hid when it is 2. Columns are never left out, as in Excel."""
    from ..formula.evaluator import Reference, _deref

    values: list[Any] = []
    for node in nodes:
        v = env.ref_or_value(node)
        if not isinstance(v, Reference):
            v = _deref(v, env)
            values.extend(v.data if isinstance(v, Vec) else [v])
            continue
        ref = _clamp_ref(env, v)
        gone = env.hidden_rows(ref.sheet)[skip - 1] if skip else ()
        for r in range(ref.r1, ref.r2 + 1):
            if r in gone:
                continue
            for c in range(ref.c1, ref.c2 + 1):
                text = env.cell_formula_text(c, r, ref.sheet)
                if skip_totals and isinstance(text, str) and _TOTAL_RE.search(text):
                    continue
                values.append(env.get_cell(c, r, ref.sheet))
    return values


_TOTAL_RE = re.compile(r"(?i)\b(SUBTOTAL|AGGREGATE)\(")

_AGGREGATE_FUNCS = {
    **_SUBTOTAL_FUNCS,
    7: "STDEV.S",
    8: "STDEV.P",
    10: "VAR.S",
    11: "VAR.P",
    12: "MEDIAN",
    13: "MODE.SNGL",
    14: "LARGE",
    15: "SMALL",
    16: "PERCENTILE.INC",
    17: "QUARTILE.INC",
    18: "PERCENTILE.EXC",
    19: "QUARTILE.EXC",
}


def AGGREGATE(env: Any, *args: Any) -> Any:
    """=AGGREGATE(function_num, options, ref1, ...) or, for function_num 14 to
    19, AGGREGATE(function_num, options, array, k). Options 2, 3, 6 and 7 skip
    errors; 4 to 7 keep nested totals; 1, 3, 5 and 7 skip hidden rows of a
    reference, whatever hid them."""
    from ..formula.evaluator import Reference, _deref

    if len(args) < 3:
        return ExcelError.VALUE
    head = []
    for node in args[:2]:
        v = _deref(env.eval_node(node), env)
        if isinstance(v, ExcelError):
            return v
        try:
            head.append(int(float(v)))
        except (TypeError, ValueError):
            return ExcelError.VALUE
    code, opt = head
    name = _AGGREGATE_FUNCS.get(code)
    if name is None or not 0 <= opt <= 7:
        return ExcelError.VALUE
    fn = env.lookup_func(name)
    if fn is None:
        return ExcelError.NAME
    if code >= 14:
        if len(args) != 4:
            return ExcelError.VALUE
        k = _deref(env.eval_node(args[3]), env)
        if isinstance(k, ExcelError):
            return k
        data_nodes = args[2:3]
    else:
        # Functions 1 to 13 take references only, as in Excel.
        if any(not isinstance(env.ref_or_value(n), Reference) for n in args[2:]):
            return ExcelError.VALUE
        data_nodes = args[2:]
    values = _total_values(env, data_nodes, skip_totals=opt < 4, skip=opt % 2)
    if opt in (2, 3, 6, 7):
        values = [v for v in values if not isinstance(v, ExcelError)]
    elif (err := _total_error(name, values)) is not None:
        return err
    return fn(Vec(values), k) if code >= 14 else fn(Vec(values))


def CELL(env: Any, *args: Any) -> Any:
    """=CELL(info_type, [reference]) for "address", "col", "row", "contents"
    and "type"; other info types are #VALUE!."""
    from ..formula.evaluator import Reference, _deref

    if not 1 <= len(args) <= 2:
        return ExcelError.VALUE
    info = _deref(env.eval_node(args[0]), env)
    if isinstance(info, ExcelError):
        return info
    if len(args) == 2:
        ref = env.resolve_ref(args[1])
        if ref is None:
            return ExcelError.VALUE
    elif env.current_cell is not None:
        c, r = env.current_cell
        ref = Reference(c, r, c, r, None)
    else:
        return ExcelError.VALUE
    key = str(info).strip().lower()
    if key == "address":
        from ..engine import col_name

        return f"${col_name(ref.c1)}${ref.r1 + 1}"
    if key == "col":
        return float(ref.c1 + 1)
    if key == "row":
        return float(ref.r1 + 1)
    v = env.get_cell(ref.c1, ref.r1, ref.sheet)
    if key == "contents":
        return 0.0 if v is None else v
    if key == "type":
        return "b" if v is None else "l" if isinstance(v, str) else "v"
    return ExcelError.VALUE


def SINGLE(env: Any, *args: Any) -> Any:
    """=SINGLE(value), Excel's `@`: implicit intersection. A one-column range
    gives its cell on the formula's row, a one-row range the one in its
    column; an array gives its first element."""
    from ..formula.evaluator import Reference, _deref

    if len(args) != 1:
        return ExcelError.VALUE
    v = env.ref_or_value(args[0])
    if isinstance(v, Reference):
        if (v.c1, v.r1) == (v.c2, v.r2):
            return env.get_cell(v.c1, v.r1, v.sheet)
        here = env.current_cell
        if here is None:
            return ExcelError.VALUE
        c, r = here
        if v.c1 == v.c2 and v.r1 <= r <= v.r2:
            return env.get_cell(v.c1, r, v.sheet)
        if v.r1 == v.r2 and v.c1 <= c <= v.c2:
            return env.get_cell(c, v.r1, v.sheet)
        return ExcelError.VALUE
    v = _deref(v, env)
    if isinstance(v, Vec):
        return v.data[0] if v.data else ExcelError.CALC
    return v


def TRIMRANGE(env: Any, *args: Any) -> Any:
    """=TRIMRANGE(range, [trim_rows], [trim_cols]) -> the reference without its
    blank outer rows and columns. 0 trims nothing, 1 leading, 2 trailing,
    3 both (the default)."""
    from ..formula.evaluator import Reference, _deref

    if not 1 <= len(args) <= 3:
        return ExcelError.VALUE
    ref = env.resolve_ref(args[0])
    if ref is None:
        return ExcelError.VALUE
    modes = []
    for node in args[1:3]:
        m = _deref(env.eval_node(node), env)
        if m is None:
            m = 3
        if isinstance(m, ExcelError):
            return m
        if int(float(m)) not in (0, 1, 2, 3):
            return ExcelError.VALUE
        modes.append(int(float(m)))
    rows_mode, cols_mode = (modes + [3, 3])[:2]
    scan = _clamp_ref(env, ref)  # past the used extent every cell is blank
    area = (scan.r2 - scan.r1 + 1) * (scan.c2 - scan.c1 + 1)
    stored = env.stored_cells(ref.sheet) if env.stored_cells else None
    if stored is not None and len(stored) < area:  # a cell not stored is blank
        cells = [(c, r) for c, r in stored if scan.c1 <= c <= scan.c2 and scan.r1 <= r <= scan.r2]
    else:
        cells = [(c, r) for r in range(scan.r1, scan.r2 + 1) for c in range(scan.c1, scan.c2 + 1)]
    used = [(c, r) for c, r in cells if env.get_cell(c, r, ref.sheet) not in (None, "")]
    if not used:
        return ExcelError.REF
    c1, c2 = ref.c1, ref.c2
    r1, r2 = ref.r1, ref.r2
    if rows_mode & 1:
        r1 = min(r for _, r in used)
    if rows_mode & 2:
        r2 = max(r for _, r in used)
    if cols_mode & 1:
        c1 = min(c for c, _ in used)
    if cols_mode & 2:
        c2 = max(c for c, _ in used)
    return Reference(c1, r1, c2, r2, ref.sheet)


def _trim_ref(mode: int) -> Callable[..., Any]:
    """A trim reference: `A:.A` is `_TRO_TRAILING(A:A)`, TRIMRANGE with ``mode``."""
    from ..formula.ast_nodes import Number

    def trim(env: Any, *args: Any) -> Any:
        if len(args) != 1:
            return ExcelError.VALUE
        return TRIMRANGE(env, args[0], Number(mode), Number(mode))

    return trim


def ISOMITTED(env: Any, *args: Any) -> bool | ExcelError:
    """=ISOMITTED(param): TRUE when a LAMBDA call left that argument out."""
    from ..formula.ast_nodes import Missing, Name
    from ..formula.evaluator import OMITTED

    if len(args) != 1:
        return ExcelError.VALUE
    node = args[0]
    if isinstance(node, Missing):
        return True
    if not isinstance(node, Name):
        return False
    found, value = env.lookup_local(node.name)
    return found and value is OMITTED


def ANCHORARRAY(env: Any, *args: Any) -> Any:
    """=ANCHORARRAY(ref), how Excel stores `A1#`: the array spilled from ref."""
    if len(args) != 1:
        return ExcelError.VALUE
    ref = env.resolve_ref(args[0])
    if ref is None:
        return ExcelError.REF
    return env.get_spill(ref.c1, ref.r1, ref.sheet)


def FORMULATEXT(env: Any, *args: Any) -> str | Vec | ExcelError:
    """=FORMULATEXT(reference) -> the formula text of the cell, or #N/A if it
    holds no formula; per cell over a range."""
    if len(args) != 1:
        return ExcelError.VALUE
    ref = env.resolve_ref(args[0])
    if ref is None:
        return ExcelError.NA
    out: list[Any] = [
        txt if isinstance(txt := env.cell_formula_text(c, r, ref.sheet), str) else ExcelError.NA
        for r in range(ref.r1, ref.r2 + 1)
        for c in range(ref.c1, ref.c2 + 1)
    ]
    return out[0] if len(out) == 1 else Vec(out, cols=ref.c2 - ref.c1 + 1)


def AREAS(env: Any, *args: Any) -> int | ExcelError:
    """=AREAS(reference) -> number of areas in a reference. Union references
    (multiple areas) are not expressible in this grammar, so a valid single
    reference is always 1 area."""
    if len(args) != 1:
        return ExcelError.VALUE
    ref = env.resolve_ref(args[0])
    return 1 if ref is not None else ExcelError.VALUE


def _lookup_cmp(a: Any, b: Any) -> int | None:
    """Order two LOOKUP operands: numbers numerically, text case-insensitively.
    Returns -1/0/1, or None when the two are not comparable (skip)."""
    an = isinstance(a, (int, float)) and not isinstance(a, bool)
    bn = isinstance(b, (int, float)) and not isinstance(b, bool)
    if an and bn:
        return -1 if a < b else (1 if a > b else 0)
    if isinstance(a, str) and isinstance(b, str):
        la, lb = a.lower(), b.lower()
        return -1 if la < lb else (1 if la > lb else 0)
    return None


_LOOKUP_HINT = "use an exact match or XLOOKUP"


def _approx_pos(
    values: Iterable[Any], lookup: Any, mt: int, name: str, hint: str
) -> int | ExcelError:
    """Index of the last value on ``lookup``'s side of the order, or -1.

    ``mt`` 1 takes values <= ``lookup``. When those values are all first,
    this is what Excel's binary search returns. When they are not, Excel's
    answer depends on where its search probes, so give #N/A. ``mt`` -1 takes
    values >= it, scanning as Excel does.
    """
    if lookup is None:
        lookup = 0  # Excel: a blank lookup value matches as 0
    best = -1
    if mt < 0:
        # Excel scans from the start: an equal value is the answer, and the
        # first smaller one ends the scan. MATCH(2,{5,4,0,3,1},-1) is 2.
        vals = list(values)
        for i, v in enumerate(vals):
            c = _lookup_cmp(v, lookup)
            if c == 0:
                return i
            if c is not None and c < 0:
                later = (_lookup_cmp(w, lookup) for w in vals[i + 1 :])
                if best < 0 and any(d is not None and d >= 0 for d in later):
                    why = f"{name}: range is not sorted descending around {_text(lookup)}; {hint}"
                    return explain(ExcelError.NA, why)
                break
            if c is not None:
                best = i
        return best
    passed = False  # a comparable value on the far side has been seen
    for i, v in enumerate(values):
        c = _lookup_cmp(v, lookup)
        if c is None:
            continue
        if c * mt > 0:
            passed = True
        elif passed:
            order = "ascending" if mt > 0 else "descending"
            why = f"{name}: range is not sorted {order} around {_text(lookup)}; {hint}"
            return explain(ExcelError.NA, why)
        else:
            best = i
    return best


def LOOKUP(lookup_value: Any, lookup_vector: Any, result_vector: Any = None) -> Any:
    """=LOOKUP(lookup_value, lookup_vector, [result_vector]). Legacy lookup.

    Vector form finds the largest value in ``lookup_vector`` that is <=
    ``lookup_value`` (the vector is assumed sorted ascending) and returns the
    aligned element of ``result_vector`` (or of ``lookup_vector`` itself).
    Array form -- ``LOOKUP(value, array)`` -- searches the first row or
    column of the array and returns from the last, whichever dimension is
    longer.
    """
    if isinstance(result_vector, Vec) and min(result_vector.shape) > 1:
        return ExcelError.NA  # Excel: result_vector must be one row or column
    if isinstance(lookup_vector, Vec) and min(lookup_vector.shape) > 1:
        # A 2D lookup range searches its first row or column, even with result_vector.
        rows, cols = lookup_vector.shape
        if cols > rows:
            search = [lookup_vector.at(1, j) for j in range(1, cols + 1)]
            result = [lookup_vector.at(rows, j) for j in range(1, cols + 1)]
        else:
            search = [lookup_vector.at(i, 1) for i in range(1, rows + 1)]
            result = [lookup_vector.at(i, cols) for i in range(1, rows + 1)]
    else:
        search = list(lookup_vector.data) if isinstance(lookup_vector, Vec) else [lookup_vector]
        result = list(search)
    if isinstance(result_vector, Vec):
        result = list(result_vector.data)
    elif result_vector is not None:
        result = [result_vector]
    best = _approx_pos(search, lookup_value, 1, "LOOKUP", "use XLOOKUP")
    if isinstance(best, ExcelError):
        return best
    if best < 0 or best >= len(result):
        return ExcelError.NA
    return result[best]


# -- Tier 3: aggregates --


def _flatten(args: tuple[Any, ...]) -> list[Any]:
    out: list[Any] = []
    for a in args:
        if isinstance(a, Vec):
            out.extend(a.data)
        else:
            out.append(a)
    return out


def _flatten_numeric(args: tuple[Any, ...]) -> list[float]:
    out: list[float] = []
    for v in _flatten(args):
        if isinstance(v, bool):
            continue  # AVERAGE/SUM ignore bools when given as values
        if isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)):
            out.append(float(v))
    return out


def COUNTA(*args: Any) -> int:
    """Count non-empty values. Excel counts `=""` and errors; only a blank is skipped."""
    return sum(1 for v in _flatten(args) if v is not None)


def COUNTBLANK(*args: Any) -> int:
    n = sum(a.tail for a in args if isinstance(a, Vec))
    for v in _flatten(args):
        if v is None or (isinstance(v, str) and v == ""):
            n += 1
    return n


def PRODUCT(*args: Any) -> float:
    nums = _flatten_numeric(args)
    if not nums:
        return 0.0  # Excel: no numbers is 0, not the empty product
    p = 1.0
    for v in nums:
        p *= v
    return p


def _coerce_a(v: Any) -> float:
    """AVERAGEA/MAXA/MINA coercion: text -> 0, bool -> 0/1, num -> num."""
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if v is None:
        return 0.0
    return 0.0  # text counts as 0


def AVERAGEA(*args: Any) -> float | ExcelError:
    vals: list[float] = []
    for v in _flatten(args):
        if v is None:
            continue
        vals.append(_coerce_a(v))
    if not vals:
        return ExcelError.DIV0
    return sum(vals) / len(vals)


def MAXA(*args: Any) -> float:
    vals = [_coerce_a(v) for v in _flatten(args) if v is not None]
    return max(vals) if vals else 0.0


def MINA(*args: Any) -> float:
    vals = [_coerce_a(v) for v in _flatten(args) if v is not None]
    return min(vals) if vals else 0.0


# -- Tier 3: stats (modern aliases for existing impls) --

# STDEV.S = STDEV (sample), STDEV.P = STDEVP (population), VAR.S/VAR.P, etc.
# Aliases registered in BUILTINS below. They reuse the existing functions.


def _covariance(x: Vec, y: Vec, sample: bool) -> float | ExcelError:
    if len(_as_vec(x).data) != len(_as_vec(y).data):
        return ExcelError.NA
    a, b = _pair_numeric(x, y)
    n = len(a)
    divisor = n - 1 if sample else n
    if divisor <= 0:
        return ExcelError.DIV0
    ma, mb = sum(a) / n, sum(b) / n
    return sum((a[i] - ma) * (b[i] - mb) for i in range(n)) / divisor


def COVARIANCE_P(x: Vec, y: Vec) -> float | ExcelError:
    return _covariance(x, y, sample=False)


def COVARIANCE_S(x: Vec, y: Vec) -> float | ExcelError:
    return _covariance(x, y, sample=True)


def MODE_MULT(*args: Any) -> Vec | ExcelError:
    """Return all values that share the maximum frequency (>= 2)."""
    data = _flatten_numeric(args)
    counts: dict[float, int] = {}
    for v in data:
        counts[v] = counts.get(v, 0) + 1
    if not counts:
        return ExcelError.NA
    top = max(counts.values())
    if top < 2:
        return ExcelError.NA
    seen: list[float] = []
    for v in data:
        if counts[v] == top and v not in seen:
            seen.append(v)
    return Vec(seen)


def PERCENTILE_EXC(rng: Vec, p: float) -> float | ExcelError:
    """Exclusive percentile: requires 1/(n+1) <= p <= n/(n+1)."""
    data = sorted(_vec_data(rng))
    n = len(data)
    if n == 0:
        return ExcelError.NUM
    pp = float(p)
    if pp < 1 / (n + 1) or pp > n / (n + 1):
        return ExcelError.NUM
    pos = pp * (n + 1) - 1  # 0-based interpolation index
    lo = int(pos)
    frac = pos - lo
    if lo + 1 >= n:
        return data[lo]
    return data[lo] + frac * (data[lo + 1] - data[lo])


def QUARTILE_EXC(rng: Vec, q: int) -> float | ExcelError:
    qi = int(q)
    if qi <= 0 or qi >= 4:
        return ExcelError.NUM
    return PERCENTILE_EXC(rng, qi / 4)


def RANK_AVG(value: float, rng: Vec, order: int = 0) -> float | ExcelError:
    data = _vec_data(rng)
    v = float(value)
    if v not in data:
        return ExcelError.NA
    sorted_data = sorted(data, reverse=int(order) == 0)
    # Average of all 1-based positions where value occurs.
    positions = [i + 1 for i, x in enumerate(sorted_data) if x == v]
    return sum(positions) / len(positions)


# -- Tier 3: stats (additional) --


def AVEDEV(*args: Any) -> float | ExcelError:
    data = _flatten_numeric(args)
    if not data:
        return ExcelError.NUM
    m = sum(data) / len(data)
    return sum(abs(v - m) for v in data) / len(data)


def DEVSQ(*args: Any) -> float:
    data = _flatten_numeric(args)
    if not data:
        return 0.0
    m = sum(data) / len(data)
    return sum((v - m) ** 2 for v in data)


def _linreg(y: Vec, x: Vec) -> tuple[float, float, int, float, float, float] | ExcelError:
    """Return (slope, intercept, n, mx, my, sxx). NB y first matches Excel."""
    if len(getattr(y, "data", [y])) != len(getattr(x, "data", [x])):
        return ExcelError.NA  # Excel: arrays of different sizes
    a, b = _pair_numeric(y, x)
    n = len(a)
    if n < 2:
        return ExcelError.DIV0
    my = sum(a) / n
    mx = sum(b) / n
    sxx = sum((b[i] - mx) ** 2 for i in range(n))
    if sxx == 0:
        return ExcelError.DIV0
    sxy = sum((b[i] - mx) * (a[i] - my) for i in range(n))
    slope = sxy / sxx
    intercept = my - slope * mx
    return (slope, intercept, n, mx, my, sxx)


def SLOPE(known_y: Vec, known_x: Vec) -> float | ExcelError:
    r = _linreg(known_y, known_x)
    if isinstance(r, ExcelError):
        return r
    return r[0]


def INTERCEPT(known_y: Vec, known_x: Vec) -> float | ExcelError:
    r = _linreg(known_y, known_x)
    if isinstance(r, ExcelError):
        return r
    return r[1]


def RSQ(known_y: Vec, known_x: Vec) -> float | ExcelError:
    a, b = _pair_numeric(known_y, known_x)
    n = len(a)
    if n < 2:
        return ExcelError.DIV0
    my, mx = sum(a) / n, sum(b) / n
    syy = sum((a[i] - my) ** 2 for i in range(n))
    sxx = sum((b[i] - mx) ** 2 for i in range(n))
    sxy = sum((b[i] - mx) * (a[i] - my) for i in range(n))
    if sxx == 0 or syy == 0:
        return ExcelError.DIV0
    return (sxy * sxy) / (sxx * syy)


def STEYX(known_y: Vec, known_x: Vec) -> float | ExcelError:
    """Standard error of predicted y."""
    a, b = _pair_numeric(known_y, known_x)
    n = len(a)
    if n < 3:
        return ExcelError.DIV0
    my, mx = sum(a) / n, sum(b) / n
    sxx = sum((b[i] - mx) ** 2 for i in range(n))
    syy = sum((a[i] - my) ** 2 for i in range(n))
    sxy = sum((b[i] - mx) * (a[i] - my) for i in range(n))
    if sxx == 0:
        return ExcelError.DIV0
    return math.sqrt((syy - (sxy * sxy) / sxx) / (n - 2))


def SKEW(*args: Any) -> float | ExcelError:
    data = _flatten_numeric(args)
    n = len(data)
    if n < 3:
        return ExcelError.DIV0
    m = sum(data) / n
    s = statistics.stdev(data)
    if s == 0:
        return ExcelError.DIV0
    factor = n / ((n - 1) * (n - 2))
    return factor * sum(((v - m) / s) ** 3 for v in data)


def KURT(*args: Any) -> float | ExcelError:
    data = _flatten_numeric(args)
    n = len(data)
    if n < 4:
        return ExcelError.DIV0
    m = sum(data) / n
    s = statistics.stdev(data)
    if s == 0:
        return ExcelError.DIV0
    factor = (n * (n + 1)) / ((n - 1) * (n - 2) * (n - 3))
    correction = (3 * (n - 1) ** 2) / ((n - 2) * (n - 3))
    return factor * sum(((v - m) / s) ** 4 for v in data) - correction


def PERCENTRANK(rng: Vec, x: float, significance: int = 3) -> float | ExcelError:
    data = sorted(_vec_data(rng))
    n = len(data)
    if n == 0:
        return ExcelError.NA
    xv = float(x)
    if xv < data[0] or xv > data[-1]:
        return ExcelError.NA
    # Find lo index where data[lo] <= xv
    lo = 0
    for i, v in enumerate(data):
        if v <= xv:
            lo = i
        else:
            break
    if data[lo] == xv:
        rank = lo / (n - 1) if n > 1 else 1.0
    else:
        # Linear interpolation between lo and lo+1
        a, b = data[lo], data[lo + 1]
        frac = (xv - a) / (b - a) if b != a else 0.0
        rank = (lo + frac) / (n - 1) if n > 1 else 1.0
    sig = max(int(significance), 1)
    factor: float = float(10**sig)
    return math.floor(rank * factor) / factor


# -- Tier 3: dates --


def DAYS(end: float, start: float) -> int | ExcelError:
    """Whole days from ``start`` to ``end``; each date drops its time first."""
    e, s = float(end), float(start)
    if not (0 <= e <= _LAST_SERIAL and 0 <= s <= _LAST_SERIAL):
        return ExcelError.NUM
    return int(e) - int(s)


def DAYS360(start: float, end: float, method: bool = False) -> int:
    """360-day calendar day count. method=False (US/NASD), True (European)."""
    # Excel reads each date to the nearest second, so 0.9999999 is the next day.
    sy, sm, sd = _ymd(round(float(start) * 86400) / 86400)
    ey, em, ed = _ymd(round(float(end) * 86400) / 86400)
    if method:  # European
        if sd == 31:
            sd = 30
        if ed == 31:
            ed = 30
    else:  # US/NASD: a start on the last day of February counts as the 30th
        feb_end = 29 if sy == 1900 else _last_day(sy, 2)
        if sd == 31 or (sm == 2 and sd == feb_end):
            sd = 30
        if ed == 31 and sd >= 30:
            ed = 30
    return (ey - sy) * 360 + (em - sm) * 30 + (ed - sd)


def WEEKNUM(serial: float, return_type: int = 1) -> int | ExcelError:
    """Excel week number. Types 1, 2 and 11-17 start the week on a given day
    (see WEEKDAY), with week 1 containing Jan 1. Type 21: ISO 8601."""
    # The date is checked before the type; a logical from a cell is #VALUE!.
    if isinstance(serial, bool):
        return ExcelError.VALUE
    if serial < 0:
        return ExcelError.NUM
    if isinstance(return_type, bool):
        return ExcelError.VALUE
    rt = int(return_type)
    d = _from_serial(float(serial)).date()
    if rt == 21:
        return d.isocalendar()[1]
    first = _WEEK_START.get(rt)
    if first is None:
        return ExcelError.NUM
    jan1 = _dt.date(d.year, 1, 1)
    return ((d - jan1).days + (jan1.weekday() - first) % 7) // 7 + 1


def ISOWEEKNUM(serial: float) -> int | ExcelError:
    """ISO 8601 week: the week's Thursday decides. Weekdays come from the
    serial, so before 1900-03-01 they follow Excel's phantom leap day."""
    day = int(float(serial))
    if day < 0:
        return ExcelError.NUM
    thu = day - _serial_weekday(day) + 3
    if thu < 1:  # a Thursday in December 1899
        return (_dt.date(1899, 12, 31) + _dt.timedelta(days=thu)).isocalendar()[1]
    jan1 = _to_serial(_dt.date(_ymd(thu)[0], 1, 1))
    return (thu - int(jan1)) // 7 + 1


def YEARFRAC(start: float, end: float, basis: int = 0) -> float | ExcelError:
    """Year fraction between two dates. basis: 0=US 30/360, 1=actual/actual,
    2=actual/360, 3=actual/365, 4=European 30/360."""
    if isinstance(basis, bool):
        return ExcelError.VALUE  # a logical basis from a cell
    b = int(basis)
    s = _from_serial(float(start)).date()
    e = _from_serial(float(end)).date()
    if e < s:
        s, e = e, s
    if b == 0:
        return _yearfrac_30_360(s, e)
    if b == 4:
        return DAYS360(_to_serial(s), _to_serial(e), method=True) / 360.0
    days = (e - s).days
    if b == 2:
        return days / 360.0
    if b == 3:
        return days / 365.0
    if b == 1:
        # Up to a year apart, 365 or 366 days; past that, the average length
        # of the years spanned. All 20 `yf-*` cases in docs/dev/excel-check.md.
        if s.year == e.year or (e.year == s.year + 1 and (s.month, s.day) >= (e.month, e.day)):
            leap = s.year == e.year and _is_leap(s.year)
            leap = leap or any(
                _is_leap(y) and s <= _dt.date(y, 2, 29) <= e for y in (s.year, e.year)
            )
            return days / (366 if leap else 365)
        years = e.year - s.year + 1
        total = sum(366 if _is_leap(y) else 365 for y in range(s.year, e.year + 1))
        return days / (total / years)
    return ExcelError.NUM


def _yearfrac_30_360(s: _dt.date, e: _dt.date) -> float:
    """YEARFRAC basis 0. Its end-of-February rules differ from DAYS360's."""

    def feb_end(d: _dt.date) -> bool:
        return d.month == 2 and (d + _dt.timedelta(days=1)).month == 3

    d1, d2 = s.day, e.day
    if d1 == 31 and d2 == 31:
        d1 = d2 = 30
    elif d1 == 31:
        d1 = 30
    elif d1 == 30 and d2 == 31:
        d2 = 30
    elif feb_end(s) and feb_end(e):
        d1 = d2 = 30
    elif feb_end(s):
        d1 = 30
    return ((e.year - s.year) * 360 + (e.month - s.month) * 30 + d2 - d1) / 360.0


def _is_leap(y: int) -> bool:
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


# -- Tier 3: information --


_ERROR_TYPE_MAP: dict[ExcelError, int] = {
    ExcelError.NULL: 1,
    ExcelError.DIV0: 2,
    ExcelError.VALUE: 3,
    ExcelError.REF: 4,
    ExcelError.NAME: 5,
    ExcelError.NUM: 6,
    ExcelError.NA: 7,
    ExcelError.SPILL: 9,
    ExcelError.CALC: 14,
}


def ERROR_TYPE(x: Any) -> int | ExcelError:
    if isinstance(x, ExcelError):
        return _ERROR_TYPE_MAP.get(x, ExcelError.NA)
    return ExcelError.NA


def TYPE(x: Any) -> int:
    """1=number, 2=text, 4=bool, 16=error, 64=array."""
    if isinstance(x, bool):
        return 4
    if isinstance(x, ExcelError):
        return 16
    if isinstance(x, Vec):
        return 64
    if isinstance(x, (int, float)):
        return 1
    if isinstance(x, str):
        return 2
    return 1


def ISNONTEXT(x: Any) -> bool:
    return not isinstance(x, str)


def ISFORMULA(env: Any, *args: Any) -> bool | Vec | ExcelError:
    """Raw-args. True if the referenced cell holds a formula; per cell over a range."""
    ref = env.resolve_ref(args[0]) if len(args) == 1 else None
    if ref is None:
        return ExcelError.VALUE
    out = [
        bool(env.cell_is_formula(c, r, ref.sheet))
        for r in range(ref.r1, ref.r2 + 1)
        for c in range(ref.c1, ref.c2 + 1)
    ]
    return out[0] if len(out) == 1 else Vec(out, cols=ref.c2 - ref.c1 + 1)


def ISREF(env: Any, *args: Any) -> bool:
    """Raw-args. True if the argument resolves to a reference (a cell, a
    range, a named range, or a reference-returning call like OFFSET)."""
    if len(args) != 1:
        return False
    return env.resolve_ref(args[0]) is not None


# -- Tier 3: text --


def CLEAN(text: Any) -> str:
    """Strip non-printable ASCII control characters (codes 0-31)."""
    return "".join(c for c in _text(text) if ord(c) >= 32)


def ENCODEURL(text: Any) -> str | ExcelError:
    """=ENCODEURL(text): UTF-8 percent-encoding; only letters, digits and `-_.~` stay."""
    out = urllib.parse.quote(_text(text), safe="")
    return ExcelError.VALUE if len(out) >= _MAX_TEXT else out


def NUMBERVALUE(text: Any, decimal_sep: str = ".", group_sep: str = ",") -> float | ExcelError:
    """=NUMBERVALUE(text, [decimal_sep], [group_sep]). Whitespace anywhere is
    dropped, and only the first character of each separator counts."""
    s = re.sub(r"[ \t\n\r]", "", _text(text))  # not a no-break space
    dec, grp = _text(decimal_sep)[:1], _text(group_sep)[:1]
    if not dec or not grp or dec == grp:
        return ExcelError.VALUE
    if dec and grp and dec in s and grp in s[s.index(dec) :]:
        return ExcelError.VALUE  # a group separator after the decimal one
    pct = len(s) - len(s.rstrip("%"))
    s = s.rstrip("%")
    if grp:
        s = s.replace(grp, "")
    if dec and dec != ".":
        s = s.replace(".", "\0").replace(dec, ".")
    if not s:
        return 0.0  # "" and "%"
    if not re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", s):
        return ExcelError.VALUE  # also "inf" and "nan", which float() takes
    v = float(s)
    return v / (100**pct) if pct else v


def FIXED(num: float, decimals: int = 2, no_commas: bool = False) -> str | ExcelError:
    """=FIXED(1234.567, -1) -> "1,230". Halves round away from zero."""
    d = int(decimals)
    if d > 127:
        return ExcelError.VALUE
    v = _round_dec(num, d, ROUND_HALF_UP) + 0.0  # + 0.0 drops a -0.0 sign
    return f"{v:{'' if no_commas else ','}.{max(d, 0)}f}"


def DOLLAR(num: float, decimals: int = 2) -> str | ExcelError:
    """=DOLLAR(-1234.567, -2) -> "($1,200)". Negatives in parentheses."""
    if int(decimals) > 127:
        return ExcelError.VALUE
    v = _round_dec(num, decimals, ROUND_HALF_UP)
    fixed = FIXED(abs(v), decimals)
    if isinstance(fixed, ExcelError):
        return fixed
    body = "$" + fixed
    return f"({body})" if v < 0 else body


def T(value: Any) -> str:
    return value if isinstance(value, str) else ""


def UNICHAR(n: int) -> str | ExcelError:
    try:
        return chr(int(n))
    except (ValueError, OverflowError):
        return ExcelError.VALUE


def UNICODE(text: Any) -> int | ExcelError:
    s = _text(text)
    if not s:
        return ExcelError.VALUE
    return ord(s[0])


# -- Tier 3: math --

_LOG_DBL_MAX = math.log(sys.float_info.max)

# Largest array a function may build: Excel's row count. Excel reports a larger
# one as #NUM!; without a cap, `SEQUENCE(1e5, 1e5)` exhausts memory.
_MAX_ARRAY_CELLS = MAX_ARRAY_CELLS

_MAX_TEXT = MAX_TEXT


def _array_too_big(rows: int, cols: int) -> bool:
    return rows * cols > _MAX_ARRAY_CELLS


def _log_comb(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def COMBIN(n: int, k: int) -> int | ExcelError:
    nn, kk = int(n), int(k)
    if nn < 0 or kk < 0 or kk > nn or _log_comb(nn, kk) > _LOG_DBL_MAX:
        return ExcelError.NUM
    return math.comb(nn, kk)


def COMBINA(n: int, k: int) -> int | ExcelError:
    """Combinations with repetition."""
    nn, kk = int(n), int(k)
    if nn < 0 or kk < 0:
        return ExcelError.NUM
    if nn == 0:
        return 1 if kk == 0 else ExcelError.NUM
    if nn > 0 and _log_comb(nn + kk - 1, kk) > _LOG_DBL_MAX:
        return ExcelError.NUM
    return math.comb(nn + kk - 1, kk)


def PERMUT(n: int, k: int) -> int | ExcelError:
    nn, kk = int(n), int(k)
    if nn < 0 or kk < 0 or kk > nn:
        return ExcelError.NUM
    if math.lgamma(nn + 1) - math.lgamma(nn - kk + 1) > _LOG_DBL_MAX:
        return ExcelError.NUM
    return math.perm(nn, kk)


def PERMUTATIONA(n: int, k: int) -> int | ExcelError:
    nn, kk = int(n), int(k)
    if nn < 0 or kk < 0 or (nn > 1 and kk * math.log(nn) > _LOG_DBL_MAX):
        return ExcelError.NUM
    return int(nn**kk)


def MULTINOMIAL(*args: Any) -> int | ExcelError:
    """Excel refuses a logical or non-numeric text anywhere, typed or read from a cell."""
    nums: list[int] = []
    for v in (v for a in args for v in (a.data if isinstance(a, Vec) else (a,))):
        if isinstance(v, ExcelError):
            return v
        if isinstance(v, bool):
            return ExcelError.VALUE
        n = 0.0 if v is None else _to_number(v)
        if isinstance(n, ExcelError):
            return n
        nums.append(int(n))
    if any(n < 0 for n in nums):
        return ExcelError.NUM
    total = sum(nums)
    log_result = math.lgamma(total + 1) - sum(math.lgamma(n + 1) for n in nums)
    if log_result > _LOG_DBL_MAX:
        return ExcelError.NUM
    num = math.factorial(total)
    den = 1
    for n in nums:
        den *= math.factorial(n)
    return num // den


def QUOTIENT(numerator: float, denominator: float) -> int | ExcelError:
    d = float(denominator)
    if d == 0:
        return ExcelError.DIV0
    return int(float(numerator) / d)


def CEILING_MATH(x: float, significance: float = 1.0, mode: int = 0) -> float | ExcelError:
    """mode=0: round toward +inf; mode!=0: round away from zero (negatives down)."""
    n = float(x)
    up = float(mode) == 0 or n >= 0
    return _to_multiple(n, abs(float(significance)), ROUND_CEILING if up else ROUND_FLOOR)


def FLOOR_MATH(x: float, significance: float = 1.0, mode: int = 0) -> float | ExcelError:
    n = float(x)
    down = float(mode) == 0 or n >= 0
    return _to_multiple(n, abs(float(significance)), ROUND_FLOOR if down else ROUND_CEILING)


def RADIANS(x: float) -> float:
    return math.radians(float(x))


def DEGREES(x: float) -> float:
    return math.degrees(float(x))


# -- Tier 3: paired sums --


def _paired_data(x: Vec, y: Vec) -> tuple[list[float], list[float]]:
    return _pair_numeric(x, y)


def SUMSQ(*args: Any) -> float:
    return sum(v * v for v in _flatten_numeric(args))


def SUMX2MY2(x: Vec, y: Vec) -> float:
    a, b = _paired_data(x, y)
    return sum(ai * ai - bi * bi for ai, bi in zip(a, b, strict=False))


def SUMX2PY2(x: Vec, y: Vec) -> float:
    a, b = _paired_data(x, y)
    return sum(ai * ai + bi * bi for ai, bi in zip(a, b, strict=False))


def SUMXMY2(x: Vec, y: Vec) -> float:
    a, b = _paired_data(x, y)
    return sum((ai - bi) ** 2 for ai, bi in zip(a, b, strict=False))


# -- Tier 3: hyperbolic --


def SINH(x: float) -> float:
    return math.sinh(float(x))


def COSH(x: float) -> float:
    return math.cosh(float(x))


def TANH(x: float) -> float:
    return math.tanh(float(x))


def ASINH(x: float) -> float:
    return math.asinh(float(x))


def ACOSH(x: float) -> float | ExcelError:
    n = float(x)
    if n < 1:
        return ExcelError.NUM
    return math.acosh(n)


def ATANH(x: float) -> float | ExcelError:
    n = float(x)
    if n <= -1 or n >= 1:
        return ExcelError.NUM
    return math.atanh(n)


# -- Tier 3: bitwise --


def _bit_arg(x: Any) -> int | ExcelError:
    """A bitwise operand: an integer in [0, 2^48), else #NUM!."""
    v = float(x)
    if v != int(v) or v < 0 or v >= (1 << 48):
        return ExcelError.NUM
    return int(v)


def BITAND(a: Any, b: Any) -> int | ExcelError:
    aa = _bit_arg(a)
    if isinstance(aa, ExcelError):
        return aa
    bb = _bit_arg(b)
    if isinstance(bb, ExcelError):
        return bb
    return aa & bb


def BITOR(a: Any, b: Any) -> int | ExcelError:
    aa = _bit_arg(a)
    if isinstance(aa, ExcelError):
        return aa
    bb = _bit_arg(b)
    if isinstance(bb, ExcelError):
        return bb
    return aa | bb


def BITXOR(a: Any, b: Any) -> int | ExcelError:
    aa = _bit_arg(a)
    if isinstance(aa, ExcelError):
        return aa
    bb = _bit_arg(b)
    if isinstance(bb, ExcelError):
        return bb
    return aa ^ bb


def BITLSHIFT(value: Any, shift: int) -> int | ExcelError:
    v = _bit_arg(value)
    if isinstance(v, ExcelError):
        return v
    s = int(shift)
    if abs(s) > 53:
        return ExcelError.NUM
    r = v << s if s >= 0 else v >> -s
    if r >= (1 << 48):
        return ExcelError.NUM
    return r


def BITRSHIFT(value: Any, shift: int) -> int | ExcelError:
    return BITLSHIFT(value, -int(shift))


# -- Tier 3: random (volatile) --


def RAND() -> float:
    return _random.random()  # noqa: S311 -- spreadsheet RNG, not cryptographic


def RANDBETWEEN(low: int, high: int) -> int:
    lo, hi = int(low), int(high)
    if lo > hi:
        lo, hi = hi, lo
    return _random.randint(lo, hi)  # noqa: S311 -- spreadsheet RNG, not cryptographic


# -- Reference / address --


def _col_letters(n: int) -> str:
    """1-based column number -> Excel letters (1->A, 27->AA)."""
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def ADDRESS(
    row: int,
    col: int,
    abs_num: int = 1,
    a1: Any = True,
    sheet: str | None = None,
) -> str | ExcelError:
    """=ADDRESS(row, col, [abs_num], [a1], [sheet])

    abs_num: 1=$A$1, 2=A$1, 3=$A1, 4=A1. a1 truthy = A1 style (default);
    falsy = R1C1 style.
    """
    r = int(row)
    c = int(col)
    an = int(abs_num)
    # Excel's sheet is 1,048,576 rows by 16,384 columns.
    if not (1 <= r <= 1048576 and 1 <= c <= 16384) or an < 1 or an > 4:
        return ExcelError.VALUE
    use_a1 = bool(a1) if not isinstance(a1, str) else a1.upper() not in ("FALSE", "0")
    if use_a1:
        col_part = ("$" if an in (1, 3) else "") + _col_letters(c)
        row_part = ("$" if an in (1, 2) else "") + str(r)
        addr = col_part + row_part
    else:
        # R1C1 style. abs_num: 1=R1C1, 2=R1C[1], 3=R[1]C1, 4=R[1]C[1].
        row_part = f"R{r}" if an in (1, 2) else f"R[{r}]"
        col_part = f"C{c}" if an in (1, 3) else f"C[{c}]"
        addr = row_part + col_part
    if sheet is not None and str(sheet) != "":
        name = str(sheet)
        bare = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name) and not re.fullmatch(
            r"(?i)[A-Z]{1,3}\d+|R\d*C\d*", name
        )
        if not bare:  # as Excel quotes it: `'A Wird One$'!$A$1`, `'A1'!$A$1`
            name = "'" + name.replace("'", "''") + "'"
        return f"{name}!{addr}"
    return addr


# -- Excel 365 array functions (1D, scalar return only -- no spilling) --


def XLOOKUP(
    lookup: Any,
    lookup_array: Vec,
    return_array: Vec,
    if_not_found: Any = None,
    match_mode: int = 0,
    search_mode: int = 1,
) -> Any:
    """=XLOOKUP(value, lookup_array, return_array, [if_not_found],
    [match_mode], [search_mode])

    match_mode: 0=exact (default), -1=exact-or-next-smaller,
                1=exact-or-next-larger, 2=wildcard.
    search_mode: 1=first-to-last (default), -1=last-to-first.
    A column ``lookup_array`` with a multi-column ``return_array`` returns
    the matching row as a Vec; a row ``lookup_array`` returns the matching
    column. Mismatched lengths give #VALUE!.
    """
    la = lookup_array.data
    ra = return_array.data
    lrows, lcols = lookup_array.shape
    rrows, rcols = return_array.shape
    # A single-row lookup_array searches columns and returns a column.
    horizontal = lrows == 1 and lcols > 1
    if (rcols if horizontal else rrows) != len(la):
        return ExcelError.VALUE
    found = _xmatch_index(lookup, lookup_array, int(match_mode), int(search_mode))
    if isinstance(found, ExcelError):
        return found
    if found < 0:
        return if_not_found if if_not_found is not None else ExcelError.NA
    if found >= len(la):
        return None  # a blank trimmed off the end of a whole-column range
    if horizontal:
        col = [return_array.at(i, found + 1) for i in range(1, rrows + 1)]
        return col[0] if rrows == 1 else Vec(col, cols=1)
    if rcols > 1:
        return Vec(ra[found * rcols : (found + 1) * rcols])
    return ra[found]


def _xmatch_index(lookup: Any, rng: Vec, mm: int, sm: int) -> int | ExcelError:
    """0-based position for XLOOKUP/XMATCH, -1 if absent. Match mode 2
    applies wildcards and 3 a regular expression; other text compares ignore case."""
    la = rng.data
    order = range(len(la) - 1, -1, -1) if sm < 0 else range(len(la))
    if mm in (2, 3) and abs(sm) == 2:
        return ExcelError.VALUE  # Excel: wildcards do not work with binary search
    if mm == 2 and isinstance(lookup, str):
        regex = _wildcard_regex(lookup)
        return next((i for i in order if regex.match(_text(la[i]))), -1)
    if mm == 3:  # a regular expression, found anywhere in the cell's text
        rx = _regex(_text(lookup), 0)
        if isinstance(rx, ExcelError):
            return rx
        return next((i for i in order if rx.search(_text(la[i])) is not None), -1)
    if mm not in (-1, 0, 1, 2):
        return ExcelError.VALUE
    # Excel ranks a blank cell above every value, and a blank lookup value
    # equals it: XLOOKUP(5,{1;2;""},,1) finds the blank. A range trimmed past
    # the used extent stands for its blank tail by one position, `len(la)` or,
    # searching backwards, the last trimmed cell.
    vals: list[tuple[int, Any]] = [(i, la[i]) for i in order]
    if rng.tail:
        vals = [(len(la) + rng.tail - 1, None), *vals] if sm < 0 else [*vals, (len(la), None)]
    if mm in (0, 2) and abs(sm) != 2:
        if lookup is None:
            return next((i for i, v in vals if v is None), -1)
        if sm >= 0:
            return _exact_pos(lookup, rng, wildcards=False)
        return next((i for i in order if _exact_match(lookup, la[i], wildcards=False)), -1)
    ranked = [(i, v) for i, v in vals if _xlookup_cmp(v, lookup) is not None]
    if abs(sm) == 2:
        # Binary search; -2 searches the reversed (descending) array.
        lo, hi = 0, len(ranked)
        while lo < hi:
            mid = (lo + hi) // 2
            if (_xlookup_cmp(ranked[mid][1], lookup) or 0) < 0:
                lo = mid + 1
            else:
                hi = mid
        if lo < len(ranked) and _xlookup_cmp(ranked[lo][1], lookup) == 0:
            return ranked[lo][0]
        if mm in (0, 2):
            return -1
        pos = lo - 1 if mm < 0 else lo
        return ranked[pos][0] if 0 <= pos < len(ranked) else -1
    # -1: exact or next smaller; 1: exact or next larger.
    best: tuple[int, Any] | None = None
    for i, v in ranked:
        c = _xlookup_cmp(v, lookup) or 0
        if c == 0:
            return i
        if c * mm > 0 and (best is None or (_xlookup_cmp(v, best[1]) or 0) * mm < 0):
            best = (i, v)
    return -1 if best is None else best[0]


def _xlookup_cmp(a: Any, b: Any) -> int | None:
    """Order for XLOOKUP/XMATCH approximate modes: numbers < text < FALSE <
    TRUE < blank. Returns None for errors, which are skipped."""

    def key(v: Any) -> tuple[int, Any] | None:
        if v is None:
            return (3, 0)
        if isinstance(v, bool):
            return (2, v)
        if isinstance(v, (int, float)):
            return (0, v)
        if isinstance(v, str):
            return (1, v.lower())
        return None

    ka, kb = key(a), key(b)
    if ka is None or kb is None:
        return None
    return -1 if ka < kb else (1 if ka > kb else 0)


def XMATCH(
    lookup: Any,
    lookup_array: Vec,
    match_mode: int = 0,
    search_mode: int = 1,
) -> int | ExcelError:
    """=XMATCH(value, lookup_array, [match_mode], [search_mode]) -> 1-based pos.

    match_mode: 0=exact, -1=exact-or-next-smaller, 1=exact-or-next-larger,
                2=wildcard. search_mode: 1=first-to-last, -1=last-to-first.
    """
    lookup_array = _as_vec(lookup_array)
    if lookup_array.is_2d and min(lookup_array.shape) > 1:
        return ExcelError.VALUE  # one row or one column only
    found = _xmatch_index(lookup, lookup_array, int(match_mode), int(search_mode))
    if isinstance(found, ExcelError):
        return found
    return found + 1 if found >= 0 else ExcelError.NA


def FILTER(rng: Vec, include: Vec, if_empty: Any = None) -> Vec | Any:
    """=FILTER(rng, include, [if_empty])

    Keeps the elements of ``rng`` whose parallel ``include`` value is truthy.
    For a 2D ``rng``, ``include`` selects whole rows (when its length matches
    the row count) or whole columns (when it matches the column count), and
    the surviving shape is preserved. A length that matches neither dimension
    yields #VALUE!. With no matches, returns ``if_empty`` (or #CALC!).
    """
    rng = _as_vec(rng)
    include = _as_vec(include)
    b = include.data
    for v in b:  # include holds logicals or numbers
        if isinstance(v, ExcelError):
            return v
        if isinstance(v, str):
            return ExcelError.VALUE
    empty = if_empty if if_empty is not None else ExcelError.CALC
    if rng.is_2d:
        rows, cols = rng.shape
        data = rng.data
        if len(b) == rows:
            out: list[Any] = []
            for i in range(rows):
                if b[i]:
                    out.extend(data[i * cols : (i + 1) * cols])
            return Vec(out, cols=cols) if out else empty
        if len(b) == cols:
            keep = [j for j in range(cols) if b[j]]
            if not keep:
                return empty
            out = []
            for i in range(rows):
                out.extend(data[i * cols + j] for j in keep)
            return Vec(out, cols=len(keep))
        return ExcelError.VALUE
    a = rng.data
    if len(a) != len(b):
        return ExcelError.VALUE
    out = [a[i] for i in range(len(a)) if b[i]]
    return Vec(out) if out else empty


def _xl_sort_key(v: Any) -> tuple[int, Any]:
    """Excel sort rank for a value: numbers < text < logical < errors.

    The leading rank separates types so unlike values never compare
    directly (Python would raise). Blanks are handled by the caller so
    they can always sort last regardless of direction.
    """
    if isinstance(v, bool):
        return (2, int(v))
    if isinstance(v, (int, float)):
        return (0, float(v))
    if isinstance(v, ExcelError):
        return (3, ERROR_TYPE(v))  # by ERROR.TYPE code: #DIV/0! before #N/A
    return (1, str(v).lower())


def _sort_order(keys: list[Any], descending: bool) -> list[int]:
    """Index order that sorts ``keys`` Excel-style: blanks (None) always
    last, remaining values by type rank then value, stable within ties."""
    nonblank = [i for i in range(len(keys)) if keys[i] is not None]
    blank = [i for i in range(len(keys)) if keys[i] is None]
    nonblank.sort(key=lambda i: _xl_sort_key(keys[i]), reverse=descending)
    return nonblank + blank


def SORT(
    rng: Vec, sort_index: int = 1, sort_order: int = 1, by_col: bool = False
) -> Vec | ExcelError:
    """=SORT(rng, [sort_index], [sort_order], [by_col])

    Sorts a 2D range by the ``sort_index``-th column (or row when ``by_col``
    is truthy), 1-based, carrying the other cells along and preserving shape.
    A 1D range sorts its values directly. ``sort_order``: 1 ascending
    (default), -1 descending. An out-of-range ``sort_index`` gives #VALUE!.
    """
    rng = _as_vec(rng)
    if int(sort_order) not in (1, -1):
        return ExcelError.VALUE
    desc = int(sort_order) == -1
    if not rng.is_2d:
        if int(sort_index) != 1:
            return ExcelError.VALUE
        order = _sort_order(list(rng.data), desc)
        return Vec([rng.data[i] for i in order])
    rows, cols = rng.shape
    data = rng.data
    si = int(sort_index)
    if by_col:
        if si < 1 or si > rows:
            return ExcelError.VALUE
        keys = [data[(si - 1) * cols + j] for j in range(cols)]
        col_order = _sort_order(keys, desc)
        out = [data[i * cols + j] for i in range(rows) for j in col_order]
        return Vec(out, cols=cols)
    if si < 1 or si > cols:
        return ExcelError.VALUE
    keys = [data[i * cols + (si - 1)] for i in range(rows)]
    row_order = _sort_order(keys, desc)
    out = [data[i * cols + j] for i in row_order for j in range(cols)]
    return Vec(out, cols=cols)


def UNIQUE(rng: Vec, by_col: bool = False, exactly_once: bool = False) -> Vec:
    """=UNIQUE(rng, [by_col], [exactly_once])

    Removes duplicates, preserving first-seen order. For a 2D range, whole
    rows are compared (or whole columns when ``by_col`` is truthy) and the
    result keeps its 2D shape. If ``exactly_once`` is truthy, only entries
    appearing exactly once are returned.
    """
    rng = _as_vec(rng)
    if rng.is_2d:
        rows, cols = rng.shape
        data = rng.data
        if by_col:
            vectors = [tuple(data[i * cols + j] for i in range(rows)) for j in range(cols)]
        else:
            vectors = [tuple(data[i * cols : (i + 1) * cols]) for i in range(rows)]
        counts: dict[tuple[Any, ...], int] = {}
        order: list[tuple[Any, ...]] = []
        for vec in vectors:
            if vec not in counts:
                counts[vec] = 0
                order.append(vec)
            counts[vec] += 1
        kept = [v for v in order if counts[v] == 1] if exactly_once else order
        if by_col:
            out = [kept[j][i] for i in range(rows) for j in range(len(kept))]
            return Vec(out, cols=len(kept) if kept else None)
        flat = [v for row in kept for v in row]
        return Vec(flat, cols=cols)
    scounts: dict[Any, int] = {}
    sorder: list[Any] = []
    for v in rng.data:
        if v not in scounts:
            scounts[v] = 0
            sorder.append(v)
        scounts[v] += 1
    if exactly_once:
        return Vec([v for v in sorder if scounts[v] == 1])
    return Vec(sorder)


def SEQUENCE(
    rows: int | None = None,
    columns: int | None = None,
    start: float | None = None,
    step: float | None = None,
) -> Vec | ExcelError:
    """=SEQUENCE(rows, [columns], [start], [step])

    Generates ``rows*columns`` numbers row-major. ``cols`` field is set so
    INDEX can re-shape the result.
    """
    # An omitted argument takes its default: `SEQUENCE(,12,,2.5)` starts at 1.
    rows = 1 if rows is None else rows
    columns = 1 if columns is None else columns
    start = 1.0 if start is None else start
    step = 1.0 if step is None else step
    if int(rows) < 0 or int(columns) < 0:
        return ExcelError.VALUE  # 0 is an empty array, #CALC!
    n_rows = int(rows)
    n_cols = max(int(columns), 1)
    if _array_too_big(n_rows, n_cols):
        return ExcelError.NUM
    s = float(start)
    st = float(step)
    total = n_rows * n_cols
    return Vec([s + i * st for i in range(total)], cols=n_cols)


def RANDARRAY(
    rows: int = 1,
    columns: int = 1,
    minimum: float = 0.0,
    maximum: float = 1.0,
    integer: bool = False,
) -> Vec | ExcelError:
    """=RANDARRAY([rows], [cols], [min], [max], [integer]). 1D Vec, cols set."""
    n_rows = max(int(rows), 1)
    n_cols = max(int(columns), 1)
    if _array_too_big(n_rows, n_cols):
        return ExcelError.NUM
    lo = float(minimum)
    hi = float(maximum)
    total = n_rows * n_cols
    if integer:
        ilo, ihi = int(lo), int(hi)
        if ilo > ihi:
            ilo, ihi = ihi, ilo
        data: list[float] = [
            float(_random.randint(ilo, ihi))  # noqa: S311
            for _ in range(total)
        ]
    else:
        if lo > hi:
            lo, hi = hi, lo
        span = hi - lo
        data = [lo + _random.random() * span for _ in range(total)]  # noqa: S311
    return Vec(data, cols=n_cols)


# -- Statistical distributions (Tier 4) --
#
# Stdlib-only implementations. Accuracy targets: full double precision
# for normal (closed-form via math.erfc and Acklam's rational inverse);
# ~1e-12 for Student-t / regularised incomplete beta (Lentz continued
# fraction with 200-iter cap); inverses by bisection to 1e-10 in p.
# Excel reference values match to >= 5 significant figures across the
# test set.


def _norm_pdf(z: float) -> float:
    return math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)


def _norm_cdf(z: float) -> float:
    # erfc keeps the lower tail: 1 + erf(z) underflows to 0 below z ~ -8.
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


# Acklam's rational approximation to the inverse standard normal CDF.
# Max relative error ~1.15e-9 before the Halley step in `_norm_s_inv`.
_ACKLAM_A = (
    -3.969683028665376e01,
    2.209460984245205e02,
    -2.759285104469687e02,
    1.383577518672690e02,
    -3.066479806614716e01,
    2.506628277459239e00,
)
_ACKLAM_B = (
    -5.447609879822406e01,
    1.615858368580409e02,
    -1.556989798598866e02,
    6.680131188771972e01,
    -1.328068155288572e01,
)
_ACKLAM_C = (
    -7.784894002430293e-03,
    -3.223964580411365e-01,
    -2.400758277161838e00,
    -2.549732539343734e00,
    4.374664141464968e00,
    2.938163982698783e00,
)
_ACKLAM_D = (
    7.784695709041462e-03,
    3.224671290700398e-01,
    2.445134137142996e00,
    3.754408661907416e00,
)


def _norm_s_inv(p: float) -> float:
    x = _acklam(p)
    # One Halley step against the erfc-based CDF, Acklam's published refinement.
    u = (_norm_cdf(x) - p) * math.sqrt(2.0 * math.pi) * math.exp(x * x / 2.0)
    return x - u / (1.0 + x * u / 2.0)


def _acklam(p: float) -> float:
    if not 0.0 < p < 1.0:
        raise ValueError("p must be in (0, 1)")
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        c, d = _ACKLAM_C, _ACKLAM_D
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        a, b = _ACKLAM_A, _ACKLAM_B
        num = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
        den = ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
        return num / den
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    c, d = _ACKLAM_C, _ACKLAM_D
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


def _betacf(a: float, b: float, x: float) -> float:
    """Lentz's modified continued fraction for the incomplete beta tail."""
    fpmin = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            return h
    return h


def _incbeta(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta I_x(a,b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _t_rt(t: float, v: float) -> float:
    """Student-t right tail Pr(T > t), without cancellation in either tail."""
    tt = t * t
    if tt < v:
        # Near 0: Pr(|T| < t) = I_y(1/2, v/2), y = t^2/(v+t^2).
        half = 0.5 * _incbeta(0.5, v / 2.0, tt / (v + tt))
        return 0.5 - half if t >= 0 else 0.5 + half
    tail = 0.5 * _incbeta(v / 2.0, 0.5, v / (v + tt))
    return tail if t >= 0 else 1.0 - tail


def _t_cdf(t: float, v: float) -> float:
    """Student-t CDF: Pr(T <= t) for v degrees of freedom."""
    return _t_rt(-t, v)


def _t_inv_2tail(p: float, v: float) -> float:
    """Inverse two-tailed Student-t: returns x >= 0 with Pr(|T| > x) = p."""
    if p >= 0.5:
        # Solve the central mass 1-p (exact here) for y = x^2/(v+x^2).
        y = _bisect_inv(lambda y: _incbeta(0.5, v / 2.0, y), 1.0 - p, 0.0, 1.0)
        return math.sqrt(v * y / (1.0 - y))
    # Solve the tail mass for w = v/(v+x^2), which keeps precision as p -> 0.
    w = _bisect_inv(lambda w: _incbeta(v / 2.0, 0.5, w), p, 0.0, 1.0)
    return math.sqrt(v * (1.0 - w) / w) if w > 0 else math.inf


def _t_inv(p: float, v: float) -> float:
    """Inverse Student-t left-tail: returns x with Pr(T <= x) = p."""
    if p <= 0 or p >= 1:
        raise ValueError("p must be in (0,1)")
    if p == 0.5:
        return 0.0
    # Symmetric: T.INV(p, v) = -T.INV(1-p, v).
    if p < 0.5:
        return -_t_inv_2tail(2.0 * p, v)
    return _t_inv_2tail(2.0 * (1.0 - p), v)


def _stirlerr(n: int) -> float:
    """log(n!) - log(sqrt(2*pi*n) * (n/e)^n): Stirling's error, for n >= 1."""
    if n > 15:
        nn = float(n) * n
        return (1 / 12 - (1 / 360 - (1 / 1260 - (1 / 1680 - 1 / (1188 * nn)) / nn) / nn) / nn) / n
    return math.lgamma(n + 1.0) - (n + 0.5) * math.log(n) + n - 0.5 * math.log(2 * math.pi)


def _bd0(x: float, m: float) -> float:
    """x*log(x/m) + m - x, without cancellation when x is near m."""
    if abs(x - m) < 0.1 * (x + m):
        v = (x - m) / (x + m)
        s = (x - m) * v
        ej = 2 * x * v
        v *= v
        j = 1
        while True:
            ej *= v
            s1 = s + ej / (2 * j + 1)
            if s1 == s:
                return s
            s, j = s1, j + 1
    return x * math.log(x / m) + m - x


def _binom_pmf(k: int, n: int, p: float) -> float:
    """Binomial PMF by Loader's saddle-point form, accurate to ~1e-15 for any n.
    The lgamma form loses ~1e-6 relative at n = 1e9 to cancellation."""
    if k < 0 or k > n:
        return 0.0
    if p == 0.0:
        return 1.0 if k == 0 else 0.0
    if p == 1.0:
        return 1.0 if k == n else 0.0
    q = 1.0 - p
    if k == 0:
        return math.exp(n * math.log1p(-p))
    if k == n:
        return math.exp(n * math.log(p))
    lc = _stirlerr(n) - _stirlerr(k) - _stirlerr(n - k) - _bd0(k, n * p) - _bd0(n - k, n * q)
    return math.exp(lc) * math.sqrt(n / (2 * math.pi * k * (n - k)))


def _pois_pmf(k: int, lam: float) -> float:
    if k < 0:
        return 0.0
    if lam == 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))


def NORM_DIST(x: float, mean: float, sd: float, cumulative: Any = True) -> float | ExcelError:
    """=NORM.DIST(x, mean, sd, cumulative)."""
    s = float(sd)
    if s <= 0:
        return ExcelError.NUM
    z = (float(x) - float(mean)) / s
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return _norm_cdf(z)
    return _norm_pdf(z) / s


def NORM_INV(p: float, mean: float = 0.0, sd: float = 1.0) -> float | ExcelError:
    pp = float(p)
    s = float(sd)
    if not 0.0 < pp < 1.0 or s <= 0:
        return ExcelError.NUM
    return float(mean) + s * _norm_s_inv(pp)


def NORM_S_DIST(z: float, cumulative: Any = True) -> float | ExcelError:
    """=NORM.S.DIST(z, cumulative). Excel 2010+ requires cumulative; legacy
    NORMSDIST is one-arg and always cumulative."""
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return _norm_cdf(float(z))
    return _norm_pdf(float(z))


def NORM_S_INV(p: float) -> float | ExcelError:
    pp = float(p)
    if not 0.0 < pp < 1.0:
        return ExcelError.NUM
    return _norm_s_inv(pp)


def _t_df(df: float) -> float | ExcelError:
    """Excel truncates T.* degrees of freedom; below 1 is #NUM!."""
    v = math.floor(float(df))
    return ExcelError.NUM if v < 1 else float(v)


def T_DIST(x: float, df: int, cumulative: Any = True) -> float | ExcelError:
    """=T.DIST(x, df, cumulative). Left-tail CDF or PDF."""
    v = _t_df(df)
    if isinstance(v, ExcelError):
        return v
    cum = _to_bool(cumulative)
    if isinstance(cum, ExcelError):
        return cum
    xv = float(x)
    if cum:
        return _t_cdf(xv, v)
    # PDF: gamma((v+1)/2) / (sqrt(v*pi)*gamma(v/2)) * (1 + x^2/v)^(-(v+1)/2)
    log_coef = math.lgamma((v + 1) / 2) - 0.5 * math.log(v * math.pi) - math.lgamma(v / 2)
    return float(math.exp(log_coef) * (1.0 + xv * xv / v) ** (-(v + 1) / 2))


def T_DIST_2T(x: float, df: int) -> float | ExcelError:
    """=T.DIST.2T(x, df). Two-tailed: Pr(|T| > |x|). x must be >= 0."""
    v = _t_df(df)
    xv = float(x)
    if isinstance(v, ExcelError) or xv < 0:
        return ExcelError.NUM
    return 2.0 * _t_rt(xv, v)


def T_DIST_RT(x: float, df: int) -> float | ExcelError:
    """=T.DIST.RT(x, df). Right-tail: Pr(T > x)."""
    v = _t_df(df)
    if isinstance(v, ExcelError):
        return v
    return _t_rt(float(x), v)


def T_INV(p: float, df: int) -> float | ExcelError:
    """=T.INV(p, df). Inverse left-tail."""
    v = _t_df(df)
    pp = float(p)
    if isinstance(v, ExcelError) or not 0.0 < pp < 1.0:
        return ExcelError.NUM
    return _t_inv(pp, v)


def T_INV_2T(p: float, df: int) -> float | ExcelError:
    """=T.INV.2T(p, df). Inverse two-tailed: returns x s.t. Pr(|T|>x)=p."""
    v = _t_df(df)
    pp = float(p)
    if isinstance(v, ExcelError) or not 0.0 < pp <= 1.0:
        return ExcelError.NUM
    if pp == 1.0:
        return 0.0
    return _t_inv_2tail(pp, v)


# Excel's binomial functions refuse this many trials or more (probed, Excel 16.114).
_BINOM_MAX_TRIALS = 2**31 - 1


def BINOM_DIST(num_s: int, trials: int, prob_s: float, cumulative: Any) -> float | ExcelError:
    """=BINOM.DIST(num_s, trials, prob_s, cumulative)."""
    k, n = int(num_s), int(trials)
    p = float(prob_s)
    if n < 0 or n >= _BINOM_MAX_TRIALS or float(num_s) < 0 or k > n or not 0.0 <= p <= 1.0:
        return ExcelError.NUM
    cumulative = _to_bool(cumulative)
    if isinstance(cumulative, ExcelError):
        return cumulative
    if cumulative:
        return _binom_cdf(k, n, p)
    return _binom_pmf(k, n, p)


# Past this many terms a CDF uses its closed form, not a sum of PMFs.
_CDF_TERMS = 1000


def _binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p).

    Sums the shorter tail outward from k by the PMF ratio until terms fall
    below 1e-17 of the sum: O(sd) terms. `_incbeta`'s continued fraction does
    not converge in its 200 steps once n passes about 1e6."""
    if k >= n or p == 0.0:
        return 1.0
    if k < 0 or p == 1.0:
        return 0.0
    q = 1.0 - p
    if k < n * p:  # lower tail
        t = s = _binom_pmf(k, n, p)
        r, i = q / p, k
        while i > 0 and t > s * 1e-17:
            t *= i / (n - i + 1) * r
            s += t
            i -= 1
        return s
    t = s = _binom_pmf(k + 1, n, p)  # upper tail
    r, i = p / q, k + 1
    while i < n and t > s * 1e-17:
        t *= (n - i) / (i + 1) * r
        s += t
        i += 1
    return 1.0 - s


def POISSON_DIST(x: int, mean: float, cumulative: Any) -> float | ExcelError:
    k = int(x)
    lam = float(mean)
    if float(x) < 0 or lam < 0:
        return ExcelError.NUM
    cumulative = _to_bool(cumulative)
    if isinstance(cumulative, ExcelError):
        return cumulative
    if cumulative:
        if k < _CDF_TERMS or lam == 0:
            return sum(_pois_pmf(i, lam) for i in range(k + 1))
        return 1.0 - _incgamma(k + 1, lam)
    return _pois_pmf(k, lam)


def EXPON_DIST(x: float, lam: float, cumulative: Any) -> float | ExcelError:
    xv = float(x)
    lv = float(lam)
    if xv < 0 or lv <= 0:
        return ExcelError.NUM
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return 1.0 - math.exp(-lv * xv)
    return lv * math.exp(-lv * xv)


def CONFIDENCE_NORM(alpha: float, sd: float, n: int) -> float | ExcelError:
    """=CONFIDENCE.NORM(alpha, sd, size). Half-width of confidence interval."""
    a = float(alpha)
    s = float(sd)
    nn = int(n)
    if not 0.0 < a < 1.0 or s <= 0 or nn < 1:
        return ExcelError.NUM
    return _norm_s_inv(1.0 - a / 2.0) * s / math.sqrt(nn)


def TDIST_LEGACY(x: float, df: int, tails: int) -> float | ExcelError:
    """Legacy TDIST(x, df, tails). x must be non-negative.
    tails=1 -> right-tail; tails=2 -> two-tailed."""
    v = float(df)
    xv = float(x)
    t = int(tails)
    if v < 1 or xv < 0 or t not in (1, 2):
        return ExcelError.NUM
    rt = 1.0 - _t_cdf(xv, v)
    return rt if t == 1 else 2.0 * rt


# -- Statistical distributions (Tier 4 heavier) --
#
# These chain off `_incbeta`/`math.lgamma` (already in this module) plus
# a regularised incomplete gamma `_incgamma` defined here. Inverses
# default to bisection on the CDF (200 iterations, 1e-12 tolerance in
# probability) — adequate for ~10 decimal digits, matching Excel's
# documented precision.


def _gamma_iters(a: float) -> int:
    """Iteration cap for `_gser` and `_gcf`: near x = a both need O(sqrt(a)) terms."""
    return 1000 + int(20 * math.sqrt(a))


def _gamma_log_prefactor(a: float, x: float) -> float:
    """log(x**a * exp(-x) / gamma(a)). For large a the direct sum cancels
    terms near a*log(a); this form uses Stirling's series instead."""
    if a < 30:
        return -x + a * math.log(x) - math.lgamma(a)
    t = (x - a) / a
    stirling = 1 / (12 * a) - 1 / (360 * a**3) + 1 / (1260 * a**5)
    return a * (math.log1p(t) - t) + 0.5 * math.log(a / (2 * math.pi)) - stirling


def _gser(a: float, x: float) -> float:
    """Series for regularised lower incomplete gamma P(a, x). Use when x < a+1."""
    if x <= 0:
        return 0.0
    ap = a
    s = 1.0 / a
    delta = s
    for _ in range(_gamma_iters(a)):
        ap += 1.0
        delta *= x / ap
        s += delta
        if abs(delta) < abs(s) * 1e-15:
            break
    return s * math.exp(_gamma_log_prefactor(a, x))


def _gcf(a: float, x: float) -> float:
    """Lentz CF for regularised upper incomplete gamma Q(a, x). Use when x >= a+1."""
    fpmin = 1e-300
    b = x + 1.0 - a
    c = 1.0 / fpmin
    d = 1.0 / b
    h = d
    for i in range(1, _gamma_iters(a)):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < fpmin:
            d = fpmin
        c = b + an / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return math.exp(_gamma_log_prefactor(a, x)) * h


def _incgamma(a: float, x: float) -> float:
    """Regularised lower incomplete gamma P(a, x) = γ(a, x) / Γ(a)."""
    if x <= 0 or a <= 0:
        return 0.0
    if x < a + 1:
        return _gser(a, x)
    return 1.0 - _gcf(a, x)


def _bisect_inv(
    cdf: Callable[[float], float], p: float, lo: float, hi: float, tol: float = 0.0
) -> float:
    """Bisect for x with cdf(x) = p, assuming cdf is monotone non-decreasing.

    Runs to full double precision in x: a tolerance in p alone leaves a tail
    quantile (p near 0) almost unconstrained. ``hi`` doubles until it brackets.
    """
    for _ in range(64):
        if cdf(hi) >= p:
            break
        lo, hi = hi, hi * 2.0
    for _ in range(1100):
        mid = 0.5 * (lo + hi)
        if not lo < mid < hi:
            break
        v = cdf(mid)
        if abs(v - p) <= tol:
            return mid
        if v < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _hypgeom_pmf(k: int, n: int, K: int, N: int) -> float:
    """P(X=k) for hypergeometric: k successes in sample of n drawn
    from population N containing K total successes."""
    if k < max(0, n - (N - K)) or k > min(n, K):
        return 0.0
    log_p = (
        math.lgamma(K + 1)
        - math.lgamma(k + 1)
        - math.lgamma(K - k + 1)
        + math.lgamma(N - K + 1)
        - math.lgamma(n - k + 1)
        - math.lgamma(N - K - n + k + 1)
        - math.lgamma(N + 1)
        + math.lgamma(n + 1)
        + math.lgamma(N - n + 1)
    )
    return math.exp(log_p)


def _negbinom_pmf(k: int, r: int, p: float) -> float:
    """P(X=k) negative binomial: k failures before r-th success, success prob p."""
    if k < 0 or r < 1 or not 0 < p <= 1:
        return 0.0
    log_p = (
        math.lgamma(k + r)
        - math.lgamma(k + 1)
        - math.lgamma(r)
        + r * math.log(p)
        + k * math.log1p(-p)
        if p < 1
        else 0.0
    )
    if p == 1:
        return 1.0 if k == 0 else 0.0
    return math.exp(log_p)


# -- F distribution --


def _f_cdf(x: float, d1: float, d2: float) -> float:
    if x <= 0:
        return 0.0
    return _incbeta(d1 / 2.0, d2 / 2.0, (d1 * x) / (d1 * x + d2))


def F_DIST(x: float, df1: int, df2: int, cumulative: Any = True) -> float | ExcelError:
    """=F.DIST(x, df1, df2, cumulative). Left-tail. Degrees of freedom are truncated."""
    xv = float(x)
    v1, v2 = float(math.floor(float(df1))), float(math.floor(float(df2)))
    if xv < 0 or v1 < 1 or v2 < 1:
        return ExcelError.NUM
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return _f_cdf(xv, v1, v2)
    if xv == 0:
        return 0.0
    log_pdf = (
        math.lgamma((v1 + v2) / 2)
        - math.lgamma(v1 / 2)
        - math.lgamma(v2 / 2)
        + (v1 / 2) * math.log(v1)
        + (v2 / 2) * math.log(v2)
        + (v1 / 2 - 1) * math.log(xv)
        - ((v1 + v2) / 2) * math.log(v2 + v1 * xv)
    )
    return math.exp(log_pdf)


def F_DIST_RT(x: float, df1: int, df2: int) -> float | ExcelError:
    """=F.DIST.RT(x, df1, df2). Right-tail; legacy FDIST signature."""
    xv = float(x)
    v1, v2 = float(math.floor(float(df1))), float(math.floor(float(df2)))
    if xv < 0 or v1 < 1 or v2 < 1:
        return ExcelError.NUM
    return 1.0 - _f_cdf(xv, v1, v2)


def F_INV(p: float, df1: int, df2: int) -> float | ExcelError:
    pp = float(p)
    v1, v2 = float(math.floor(float(df1))), float(math.floor(float(df2)))
    if not 0.0 <= pp <= 1.0 or v1 < 1 or v2 < 1:
        return ExcelError.NUM
    if pp == 0:
        return 0.0
    return _bisect_inv(lambda x: _f_cdf(x, v1, v2), pp, 0.0, 1e8)


def F_INV_RT(p: float, df1: int, df2: int) -> float | ExcelError:
    pp = float(p)
    if not 0.0 < pp <= 1.0:
        return ExcelError.NUM
    return F_INV(1.0 - pp, df1, df2)


# -- Chi-square distribution --


def _chi2_cdf(x: float, df: float) -> float:
    if x <= 0:
        return 0.0
    return _incgamma(df / 2.0, x / 2.0)


def CHISQ_DIST(x: float, df: int, cumulative: Any = True) -> float | ExcelError:
    """=CHISQ.DIST(x, df, cumulative). Left-tail. ``df`` is truncated, as in Excel."""
    xv = float(x)
    v = float(math.floor(float(df)))
    if xv < 0 or v < 1:
        return ExcelError.NUM
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return _chi2_cdf(xv, v)
    if xv == 0:
        return 0.0 if v != 2 else 0.5
    log_pdf = (v / 2 - 1) * math.log(xv) - xv / 2 - (v / 2) * math.log(2) - math.lgamma(v / 2)
    return math.exp(log_pdf)


def CHISQ_DIST_RT(x: float, df: int) -> float | ExcelError:
    """=CHISQ.DIST.RT(x, df). Right-tail; legacy CHIDIST."""
    xv = float(x)
    v = float(math.floor(float(df)))
    if xv < 0 or v < 1:
        return ExcelError.NUM
    return 1.0 - _chi2_cdf(xv, v)


def CHISQ_INV(p: float, df: int) -> float | ExcelError:
    pp = float(p)
    v = float(math.floor(float(df)))
    if not 0.0 <= pp <= 1.0 or v < 1:
        return ExcelError.NUM
    if pp == 0:
        return 0.0
    return _bisect_inv(lambda x: _chi2_cdf(x, v), pp, 0.0, 1e8)


def CHISQ_INV_RT(p: float, df: int) -> float | ExcelError:
    pp = float(p)
    if not 0.0 < pp <= 1.0:
        return ExcelError.NUM
    return CHISQ_INV(1.0 - pp, df)


def CHISQ_TEST(actual: Vec, expected: Vec) -> float | ExcelError:
    """=CHISQ.TEST(actual, expected) -> the right-tail p-value of the
    chi-square statistic. df is (rows-1)(cols-1) for a table, n-1 for one
    row or column. Ranges of different sizes are #N/A, as in Excel."""
    av, ev_ = _as_vec(actual), _as_vec(expected)
    if av.shape != ev_.shape:
        return ExcelError.NA
    rows, cols = av.shape
    df = (rows - 1) * (cols - 1) if rows > 1 and cols > 1 else rows * cols - 1
    if df < 1:
        return ExcelError.NA
    # Pairs where either side is not a number are left out, position by position.
    pairs = [(x, y) for x, y in zip(av.data, ev_.data, strict=True) if _is_num(x) and _is_num(y)]
    a = [float(x) for x, _ in pairs]
    e = [float(y) for _, y in pairs]
    if any(ev <= 0 for ev in e):
        return ExcelError.NUM
    chi2 = sum((ai - ei) ** 2 / ei for ai, ei in zip(a, e, strict=True))
    return 1.0 - _chi2_cdf(chi2, df)


# -- Gamma distribution --


def _gamma_cdf(x: float, alpha: float, beta: float) -> float:
    if x <= 0:
        return 0.0
    return _incgamma(alpha, x / beta)


def GAMMA(x: float) -> float | ExcelError:
    """=GAMMA(x). Returns Γ(x)."""
    xv = float(x)
    if xv == int(xv) and xv <= 0:
        return ExcelError.NUM  # poles at non-positive integers
    try:
        return math.gamma(xv)
    except (ValueError, OverflowError):
        return ExcelError.NUM


def GAMMALN(x: float) -> float | ExcelError:
    """=GAMMALN(x). Returns ln(Γ(x)). Domain x > 0."""
    xv = float(x)
    if xv <= 0:
        return ExcelError.NUM
    return math.lgamma(xv)


def GAMMA_DIST(x: float, alpha: float, beta: float, cumulative: Any = True) -> float | ExcelError:
    """=GAMMA.DIST(x, alpha, beta, cumulative)."""
    xv, av, bv = float(x), float(alpha), float(beta)
    if xv < 0 or av <= 0 or bv <= 0:
        return ExcelError.NUM
    cum = _to_bool(cumulative)
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return _gamma_cdf(xv, av, bv)
    if xv == 0:
        if av < 1:
            return ExcelError.NUM  # the density is infinite at 0
        return 0.0 if av != 1 else 1.0 / bv
    log_pdf = (av - 1) * math.log(xv) - xv / bv - av * math.log(bv) - math.lgamma(av)
    return math.exp(log_pdf)


def GAMMA_INV(p: float, alpha: float, beta: float) -> float | ExcelError:
    pp, av, bv = float(p), float(alpha), float(beta)
    if not 0.0 <= pp < 1.0 or av <= 0 or bv <= 0:
        return ExcelError.NUM  # p = 1 has no finite quantile
    if pp == 0:
        return 0.0
    # Mode-anchored upper bound: 100 * mean = 100 * alpha * beta is generous.
    hi = max(100.0 * av * bv, 1e3)
    return _bisect_inv(lambda x: _gamma_cdf(x, av, bv), pp, 0.0, hi)


# -- Beta distribution --


def BETA_DIST(
    x: float,
    alpha: float,
    beta: float,
    cumulative: Any = True,
    a: float = 0.0,
    b: float = 1.0,
) -> float | ExcelError:
    """=BETA.DIST(x, alpha, beta, cumulative, [A], [B]). Defaults to [0,1]."""
    xv, av, bv = float(x), float(alpha), float(beta)
    lo, hi = float(a), float(b)
    if av <= 0 or bv <= 0 or hi <= lo or xv < lo or xv > hi:
        return ExcelError.NUM
    z = (xv - lo) / (hi - lo)
    cum = _to_bool(cumulative)
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return _incbeta(av, bv, z)
    if z == 0 or z == 1:
        return 0.0
    log_pdf = (
        math.lgamma(av + bv)
        - math.lgamma(av)
        - math.lgamma(bv)
        + (av - 1) * math.log(z)
        + (bv - 1) * math.log1p(-z)
    )
    return math.exp(log_pdf) / (hi - lo)


def BETA_INV(
    p: float, alpha: float, beta: float, a: float = 0.0, b: float = 1.0
) -> float | ExcelError:
    pp, av, bv = float(p), float(alpha), float(beta)
    lo, hi = float(a), float(b)
    if not 0.0 < pp < 1.0 or av <= 0 or bv <= 0 or hi <= lo:
        return ExcelError.NUM  # Excel: p = 0 and p = 1 are #NUM!
    if pp > 0.5:
        # Solve the upper tail I_{1-z}(b, a) = 1-p, exact here, for precision near 1.
        w = _bisect_inv(lambda w: _incbeta(bv, av, w), 1.0 - pp, 0.0, 1.0)
        return hi - w * (hi - lo)
    z = _bisect_inv(lambda x: _incbeta(av, bv, x), pp, 0.0, 1.0)
    return lo + z * (hi - lo)


# -- Lognormal --


def LOGNORM_DIST(x: float, mean: float, sd: float, cumulative: Any = True) -> float | ExcelError:
    """=LOGNORM.DIST(x, mean, sd, cumulative). Lognormal of underlying N(mean, sd)."""
    xv, mu, sigma = float(x), float(mean), float(sd)
    if xv <= 0 or sigma <= 0:
        return ExcelError.NUM
    z = (math.log(xv) - mu) / sigma
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return _norm_cdf(z)
    return _norm_pdf(z) / (xv * sigma)


def LOGNORM_INV(p: float, mean: float, sd: float) -> float | ExcelError:
    pp, mu, sigma = float(p), float(mean), float(sd)
    if not 0.0 < pp < 1.0 or sigma <= 0:
        return ExcelError.NUM
    return math.exp(mu + sigma * _norm_s_inv(pp))


# -- Weibull --


def WEIBULL_DIST(x: float, alpha: float, beta: float, cumulative: Any = True) -> float | ExcelError:
    """=WEIBULL.DIST(x, shape, scale, cumulative)."""
    xv, av, bv = float(x), float(alpha), float(beta)
    if xv < 0 or av <= 0 or bv <= 0:
        return ExcelError.NUM
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return 1.0 - math.exp(-((xv / bv) ** av))
    return float((av / bv) * (xv / bv) ** (av - 1) * math.exp(-((xv / bv) ** av)))


# -- Hypergeometric --


def HYPGEOM_DIST(
    sample_s: int, num_sample: int, pop_s: int, num_pop: int, cumulative: Any = False
) -> float | ExcelError:
    """=HYPGEOM.DIST(sample_s, number_sample, population_s, number_pop, cumulative)."""
    k, n, K, N = int(sample_s), int(num_sample), int(pop_s), int(num_pop)
    if k < 0 or n < 0 or K < 0 or N < 0 or n > N or K > N or k > n or k > K:
        return ExcelError.NUM
    cum = _to_bool(cumulative)  # text other than TRUE/FALSE is #VALUE!
    if isinstance(cum, ExcelError):
        return cum
    if cum:
        return sum(_hypgeom_pmf(i, n, K, N) for i in range(k + 1))
    return _hypgeom_pmf(k, n, K, N)


# -- Negative binomial --


def NEGBINOM_DIST(
    num_f: int, num_s: int, prob_s: float, cumulative: Any = False
) -> float | ExcelError:
    """=NEGBINOM.DIST(num_failures, num_success, prob_success, cumulative)."""
    f, r = int(num_f), int(num_s)
    p = float(prob_s)
    # Excel refuses p = 1 too (IronCalc `BINOM.xlsx`, NEGBINOM.DIST!E33).
    if f < 0 or r < 1 or not 0 < p < 1:
        return ExcelError.NUM
    cumulative = _to_bool(cumulative)
    if isinstance(cumulative, ExcelError):
        return cumulative
    if cumulative:
        return sum(_negbinom_pmf(i, r, p) for i in range(f + 1))
    return _negbinom_pmf(f, r, p)


# -- Inverse binomial CDF (CRITBINOM) --


def BINOM_INV(trials: int, prob_s: float, alpha: float) -> int | ExcelError:
    """=BINOM.INV(trials, prob_s, alpha). Smallest k with binomial CDF >= alpha."""
    n = int(trials)
    p = float(prob_s)
    a = float(alpha)
    # Excel refuses p = 1 and alpha 0 or 1, though its help says [0, 1]
    # (IronCalc `BINOM.xlsx`, BINOM.INV rows 3, 4 and 25).
    if n < 0 or n >= _BINOM_MAX_TRIALS or not 0.0 <= p < 1.0 or not 0.0 < a < 1.0:
        return ExcelError.NUM
    if p == 0.0:
        return 0
    # Start at the normal quantile, then step one k at a time: O(sd), not O(n).
    sd = math.sqrt(n * p * (1.0 - p))
    k = min(max(int(n * p + sd * _norm_s_inv(a)), 0), n)
    cum = _binom_cdf(k, n, p)
    while cum < a and k < n:
        k += 1
        cum += _binom_pmf(k, n, p)
    while k > 0 and cum - _binom_pmf(k, n, p) >= a:
        cum -= _binom_pmf(k, n, p)
        k -= 1
    return k


# -- Hypothesis tests --


def T_TEST(array1: Vec, array2: Vec, tails: int, ttype: int) -> float | ExcelError:
    """=T.TEST(array1, array2, tails, type).

    type: 1 = paired, 2 = two-sample equal variance, 3 = two-sample
    unequal variance (Welch). tails: 1 or 2.
    """
    a = _vec_data(array1)
    b = _vec_data(array2)
    tt = int(ttype)
    tl = int(tails)
    if tt not in (1, 2, 3) or tl not in (1, 2):
        return ExcelError.NUM
    if tt == 1:
        # Paired: a position counts only when both cells hold numbers.
        xa, xb = _as_vec(array1).data, _as_vec(array2).data
        if len(xa) != len(xb):
            return ExcelError.NA
        a, b = [], []
        for u, v in zip(xa, xb, strict=True):
            if _is_num(u) and _is_num(v):
                a.append(float(u))
                b.append(float(v))
        if len(a) < 2:
            return ExcelError.DIV0
        diffs = [ai - bi for ai, bi in zip(a, b, strict=True)]
        n = len(diffs)
        m = sum(diffs) / n
        var = sum((d - m) ** 2 for d in diffs) / (n - 1)
        if var == 0:
            return ExcelError.DIV0
        t = m / math.sqrt(var / n)
        df = float(n - 1)
    else:
        n1, n2 = len(a), len(b)
        if n1 < 2 or n2 < 2:
            return ExcelError.NUM
        m1, m2 = sum(a) / n1, sum(b) / n2
        v1 = sum((x - m1) ** 2 for x in a) / (n1 - 1)
        v2 = sum((x - m2) ** 2 for x in b) / (n2 - 1)
        if tt == 2:
            sp2 = ((n1 - 1) * v1 + (n2 - 1) * v2) / (n1 + n2 - 2)
            if sp2 == 0:
                return ExcelError.DIV0
            t = (m1 - m2) / math.sqrt(sp2 * (1 / n1 + 1 / n2))
            df = float(n1 + n2 - 2)
        else:  # Welch
            denom = v1 / n1 + v2 / n2
            if denom == 0:
                return ExcelError.DIV0
            t = (m1 - m2) / math.sqrt(denom)
            df = denom**2 / ((v1 / n1) ** 2 / (n1 - 1) + (v2 / n2) ** 2 / (n2 - 1))
    rt = 1.0 - _t_cdf(abs(t), df)
    return rt if tl == 1 else 2.0 * rt


def Z_TEST(array: Vec, x: float, sigma: float | None = None) -> float | ExcelError:
    """=Z.TEST(array, x, [sigma]). One-tailed P(Z > z) where
    z = (mean(array) - x) / (sigma / sqrt(n)). Sample stdev used when
    sigma is omitted.
    """
    data = _vec_data(array)
    n = len(data)
    if n < 1:
        return ExcelError.NUM
    m = sum(data) / n
    if sigma is None:
        if n < 2:
            return ExcelError.DIV0
        s = statistics.stdev(data)
    else:
        s = float(sigma)
    if s <= 0:
        return ExcelError.NUM
    z = (m - float(x)) / (s / math.sqrt(n))
    return 1.0 - _norm_cdf(z)


def CONFIDENCE_T(alpha: float, sd: float, n: int) -> float | ExcelError:
    """=CONFIDENCE.T(alpha, sd, size). Half-width using Student-t critical."""
    a = float(alpha)
    s = float(sd)
    nn = int(n)
    if not 0.0 < a < 1.0 or s <= 0 or nn < 1:
        return ExcelError.NUM
    if nn == 1:
        return ExcelError.DIV0  # no degrees of freedom
    return _t_inv_2tail(a, nn - 1) * s / math.sqrt(nn)


def STANDARDIZE(x: float, mean: float, sd: float) -> float | ExcelError:
    """=STANDARDIZE(x, mean, sd). z = (x - mean) / sd."""
    s = float(sd)
    if s <= 0:
        return ExcelError.NUM
    return (float(x) - float(mean)) / s


def PHI(x: float) -> float:
    """=PHI(x). Standard normal density at x."""
    return _norm_pdf(float(x))


def PROB(
    x_range: Vec, prob_range: Vec, lower_limit: float, upper_limit: float | None = None
) -> float | ExcelError:
    """=PROB(x_range, prob_range, lower, [upper]).

    Sums prob_range[i] for x_range[i] in [lower, upper]. With no
    upper, returns the probability at lower exactly.
    """
    if len(x_range.data) != len(prob_range.data):
        return ExcelError.NA
    xs = _vec_data(x_range)
    ps = _vec_data(prob_range)
    if not xs or not ps:
        return ExcelError.DIV0  # no numbers: text only
    if len(xs) != len(ps):
        return ExcelError.NUM
    if any(p < 0 for p in ps) or not math.isclose(sum(ps), 1.0, abs_tol=1e-9):
        return ExcelError.NUM
    lo = float(lower_limit)
    hi = lo if upper_limit is None else float(upper_limit)
    return sum(p for x, p in zip(xs, ps, strict=True) if lo <= x <= hi)


# -- Math: error function --


def ERF(lower: float, upper: float | None = math.nan) -> float | ExcelError:
    """=ERF(lower, [upper]). One-arg form returns erf(lower); two-arg
    returns erf(upper) - erf(lower). NaN marks `upper` left out; a blank
    cell passed for it is 0, as in Excel."""
    a = float(lower)
    if upper is not None and math.isnan(upper):
        return math.erf(a)
    return math.erf(0.0 if upper is None else float(upper)) - math.erf(a)


def ERFC(x: float) -> float:
    """=ERFC(x). Complementary error function: 1 - erf(x)."""
    return math.erfc(float(x))


# -- Tier 4: text parsing --


def _not_found(v: Any) -> str | ExcelError:
    """``if_not_found`` as text: a blank cell is "". The default is #N/A."""
    return v if isinstance(v, ExcelError) else _text(v)


def _text_cut(
    after: bool,
    text: Any,
    delimiter: Any,
    instance: Any,
    match_mode: Any,
    match_end: Any,
    if_not_found: Any,
) -> Any:
    """TEXTBEFORE (``after`` False) / TEXTAFTER. ``match_end`` makes the end of
    the text a delimiter, or its start when searching back (negative instance)."""
    for a in (text, delimiter, instance, match_mode, match_end):
        err = a if isinstance(a, ExcelError) else (a.first_error() if isinstance(a, Vec) else None)
        if err:
            return err  # if_not_found is only an error when it is returned
    s = _text(text)
    if isinstance(delimiter, Vec):
        delims = [_text(d) for d in delimiter.data]
    elif isinstance(delimiter, (list, tuple)):
        delims = list(delimiter)
    else:
        delims = [_text(delimiter)]
    two_args = type(instance) is int  # a given number arrives as float
    inst = math.floor(instance)
    if inst == 0:
        return ExcelError.VALUE
    if not two_args and all(len(d) > len(s) for d in delims):
        return ExcelError.VALUE  # Excel: the delimiter is longer than the text
    me = int(match_end)
    if me not in (0, 1) or me != match_end:
        return ExcelError.VALUE
    if not any(delims):
        # An empty delimiter matches at the start, or at the end searching back.
        whole_after = (inst > 0) == after
        return s if whole_after else ""
    case_fold = bool(int(match_mode))
    haystack = s.lower() if case_fold else s
    matches: list[tuple[int, int]] = []  # (start, len) sorted by start
    for d in delims:
        if not d:
            continue
        dc = d.lower() if case_fold else d
        i = haystack.find(dc)
        while i >= 0:
            matches.append((i, len(d)))
            i = haystack.find(dc, i + 1)
    matches.sort()
    if me:
        if inst > 0:
            matches.append((len(s), 0))
        else:
            matches.insert(0, (0, 0))
    k = inst - 1 if inst > 0 else len(matches) + inst
    if not 0 <= k < len(matches):
        if isinstance(if_not_found, Vec):
            return Vec([_not_found(v) for v in if_not_found.data], cols=if_not_found.cols)
        return _not_found(if_not_found)
    start, n = matches[k]
    return s[start + n :] if after else s[:start]


def TEXTBEFORE(
    text: str,
    delimiter: Any,
    instance: int = 1,
    match_mode: int = 0,
    match_end: int = 0,
    if_not_found: Any = ExcelError.NA,
) -> Any:
    """=TEXTBEFORE(text, delimiter, [instance], [match_mode], [match_end], [if_not_found]).

    The text before the n-th ``delimiter`` (from the end when negative).
    ``match_mode`` nonzero ignores case. Several delimiters may be given.
    """
    return _text_cut(False, text, delimiter, instance, match_mode, match_end, if_not_found)


def TEXTAFTER(
    text: str,
    delimiter: Any,
    instance: int = 1,
    match_mode: int = 0,
    match_end: int = 0,
    if_not_found: Any = ExcelError.NA,
) -> Any:
    """=TEXTAFTER(text, delimiter, [instance], [match_mode], [match_end], [if_not_found])."""
    return _text_cut(True, text, delimiter, instance, match_mode, match_end, if_not_found)


def TEXTSPLIT(
    text: str,
    col_delimiter: Any,
    row_delimiter: Any = None,
    ignore_empty: int = 0,
    match_mode: int = 0,
    pad_with: Any = None,
) -> Vec | ExcelError:
    """=TEXTSPLIT(text, col_delim, [row_delim], [ignore_empty], [match_mode], [pad_with]).

    Returns a 1D ``Vec`` (rows flattened with ``cols`` set) of the split
    parts. Multiple delimiters are supported as list/tuple. Short rows are
    filled with ``pad_with``, or #N/A.
    """
    s = _text(text)
    case_fold = bool(int(match_mode))

    def _delims(dlm: Any) -> list[str]:
        if isinstance(dlm, Vec):
            return [d for d in (_text(x) for x in dlm.data) if d]
        items = list(dlm) if isinstance(dlm, (list, tuple)) else [_text(dlm)]
        return [d for d in items if d]

    if not _delims(col_delimiter) and not _delims(row_delimiter):
        return ExcelError.VALUE  # nothing to split on

    def _splitall(t: str, dlm: Any) -> list[str]:
        delims = _delims(dlm)
        if not delims:
            return [t]
        # Case-insensitive split via regex.
        pattern = "|".join(re.escape(d) for d in delims)
        flags = re.IGNORECASE if case_fold else 0
        return re.split(pattern, t, flags=flags)

    if row_delimiter is None or (isinstance(row_delimiter, str) and row_delimiter == ""):
        parts = _splitall(s, col_delimiter)
        if int(ignore_empty):
            parts = [p for p in parts if p != ""]
        if not parts:
            return ExcelError.NA
        return Vec(list(parts), cols=len(parts))
    rows = _splitall(s, row_delimiter)
    grid: list[list[Any]] = [_splitall(r, col_delimiter) for r in rows]
    if int(ignore_empty):
        grid = [[c for c in row if c != ""] for row in grid]
        grid = [r for r in grid if r]
    if not grid:
        return ExcelError.NA
    n_cols = max(len(r) for r in grid)
    pad = ExcelError.NA if pad_with is None else _text(pad_with)
    flat: list[Any] = []
    for r in grid:
        flat.extend(r + [pad] * (n_cols - len(r)))
    return Vec(flat, cols=n_cols)


# -- Tier 4: number-base conversion --
#
# Excel uses 10-digit two's-complement for negative inputs/outputs in the
# DEC2BIN/DEC2OCT/DEC2HEX family: the high bit of a 10-digit string in
# the source base indicates a negative number.


class _NoPlaces:
    """Default for an absent `places` argument; None is a blank cell (0 places)."""


_NO_PLACES: Any = _NoPlaces()


def _dec_to_base(n: int, base: int, places: Any) -> str | ExcelError:
    # Excel validates places (1..10, bool is #VALUE!) even for a negative
    # number, whose 10-digit output ignores it.
    p: int | None = None
    if places is not _NO_PLACES:
        if isinstance(places, bool):
            return ExcelError.VALUE
        p = 0 if places is None else int(places)
        if p < 1 or p > 10:
            return ExcelError.NUM
    if n < 0:
        # Two's complement in the base's 10-digit representation.
        n = base**10 + n
        if n < 0:
            return ExcelError.NUM
        s = ""
        while n:
            d = n % base
            s = (chr(ord("0") + d) if d < 10 else chr(ord("A") + d - 10)) + s
            n //= base
        s = s.rjust(10, "0")
        return s
    digits = ""
    if n == 0:
        digits = "0"
    while n:
        d = n % base
        digits = (chr(ord("0") + d) if d < 10 else chr(ord("A") + d - 10)) + digits
        n //= base
    if p is None:
        return digits
    if len(digits) > p:
        return ExcelError.NUM
    return digits.rjust(p, "0")


def _base_to_dec(s: Any, base: int) -> int | ExcelError:
    if isinstance(s, bool):
        return ExcelError.VALUE
    if s is None:
        return 0  # a blank cell reads as 0
    text = _text(s).strip().upper()
    # Digits only: `int()` would also take a sign or `_`. Negatives are
    # 10-digit two's complement.
    if not text or len(text) > 10 or not text.isalnum():
        return ExcelError.NUM
    try:
        n = int(text, base)
    except ValueError:
        return ExcelError.NUM
    # 10-digit two's-complement: if leading digit makes value >= base^9 * (base/2),
    # interpret as negative. Easiest: if length == 10 and n >= base**10 / 2.
    if len(text) == 10 and n >= base**10 // 2:
        n -= base**10
    return n


def _dec_to(number: Any, base: int, places: Any) -> str | ExcelError:
    """DEC2BIN/OCT/HEX: the range is the 10-digit two's-complement range of `base`."""
    if isinstance(number, bool):
        return ExcelError.VALUE
    n = int(number or 0)
    if n < -(base**10 // 2) or n >= base**10 // 2:
        return ExcelError.NUM
    return _dec_to_base(n, base, places)


def _base_to(text: Any, src: int, dst: int, places: Any) -> str | ExcelError:
    n = _base_to_dec(text, src)
    if isinstance(n, ExcelError):
        return n
    if n < -(dst**10 // 2) or n >= dst**10 // 2:
        return ExcelError.NUM
    return _dec_to_base(n, dst, places)


def DEC2BIN(number: int, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _dec_to(number, 2, places)


def DEC2OCT(number: int, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _dec_to(number, 8, places)


def DEC2HEX(number: int, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _dec_to(number, 16, places)


def BIN2DEC(text: Any) -> int | ExcelError:
    return _base_to_dec(text, 2)


def OCT2DEC(text: Any) -> int | ExcelError:
    return _base_to_dec(text, 8)


def HEX2DEC(text: Any) -> int | ExcelError:
    return _base_to_dec(text, 16)


def BIN2OCT(text: Any, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _base_to(text, 2, 8, places)


def BIN2HEX(text: Any, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _base_to(text, 2, 16, places)


def OCT2BIN(text: Any, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _base_to(text, 8, 2, places)


def OCT2HEX(text: Any, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _base_to(text, 8, 16, places)


def HEX2BIN(text: Any, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _base_to(text, 16, 2, places)


def HEX2OCT(text: Any, places: int | None = _NO_PLACES) -> str | ExcelError:
    return _base_to(text, 16, 8, places)


# -- Tier 4: forecasting --


def FORECAST(x: float, known_y: Vec, known_x: Vec) -> float | ExcelError:
    """=FORECAST(x, known_y, known_x). Single-point linear forecast."""
    r = _linreg(known_y, known_x)
    if isinstance(r, ExcelError):
        return r
    slope, intercept, *_ = r
    return intercept + slope * float(x)


def FORECAST_LINEAR(x: float, known_y: Vec, known_x: Vec) -> float | ExcelError:
    """=FORECAST.LINEAR. Identical to FORECAST in Excel 2016+."""
    return FORECAST(x, known_y, known_x)


# -- Phase 4: regression family with multi-regressor support --
#
# Hand-rolled Gauss-Jordan with partial pivoting on the normal-equations
# matrix X'X β = X'y. Adequate for the typical workbook case (n up to a
# few thousand, k up to ~10). Highly ill-conditioned designs may lose
# precision -- if that becomes a problem, swap in a QR factorisation
# without changing the call sites.


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float] | ExcelError:
    """Solve Ax = b for square A.

    Tries ``numpy.linalg.solve`` first (LAPACK-backed; ~100× faster on
    large systems and more accurate on ill-conditioned designs). Falls
    back to a pure-Python Gauss-Jordan elimination with partial
    pivoting when numpy isn't installed. Returns x (length n) or #NUM!
    if A is singular within tolerance.
    """
    n = len(a)
    if n == 0 or any(len(row) != n for row in a) or len(b) != n:
        return ExcelError.VALUE
    try:
        import numpy as _np  # noqa: I001
    except ImportError:
        _np = None  # type: ignore[assignment]
    if _np is not None:
        try:
            sol = _np.linalg.solve(_np.asarray(a, dtype=float), _np.asarray(b, dtype=float))
            return [float(v) for v in sol]
        except _np.linalg.LinAlgError:
            return ExcelError.NUM
    # Pure-Python Gauss-Jordan with partial pivoting.
    m = [list(a[i]) + [b[i]] for i in range(n)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot_row][col]) < 1e-15:
            return ExcelError.NUM
        if pivot_row != col:
            m[col], m[pivot_row] = m[pivot_row], m[col]
        piv = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= piv
        for r in range(n):
            if r == col or m[r][col] == 0:
                continue
            factor = m[r][col]
            for j in range(col, n + 1):
                m[r][j] -= factor * m[col][j]
    return [row[n] for row in m]


def _reg_shape(v: Any) -> tuple[int, int]:
    if not isinstance(v, Vec):
        return 1, 1
    return v.full or v.shape


def _reg_matrix(v: Any) -> tuple[int, int, list[float]] | ExcelError:
    """A LINEST/TREND argument as (rows, cols, row-major numbers); a blank or
    non-numeric element is #VALUE!."""
    rows, cols = _reg_shape(v)
    data = v.data if isinstance(v, Vec) else [v]
    if isinstance(v, Vec) and v.tail:
        return ExcelError.VALUE  # trimmed trailing blanks
    out: list[float] = []
    for e in data:
        if isinstance(e, ExcelError):
            return e
        if isinstance(e, bool) or not isinstance(e, (int, float)):
            return ExcelError.VALUE
        out.append(float(e))
    return rows, cols, out


def _reg_inputs(
    known_y: Any, known_x: Any
) -> tuple[list[float], list[list[float]], str] | ExcelError:
    """(y, regressor columns, orientation) for LINEST/TREND.

    Excel: x shaped as y is one regressor; with a single-column y each x column
    is a regressor, with a single-row y each x row is. Other shapes are #REF!,
    checked before the values.
    """
    ry, cy = _reg_shape(known_y)
    orient = "row" if ry == 1 and cy > 1 else "col"
    if known_x is not None:
        rx, cx = _reg_shape(known_x)
        if (rx, cx) == (ry, cy):
            orient = "same"
        elif cy == 1 and rx == ry:
            orient = "col"
        elif ry == 1 and cx == cy:
            orient = "row"
        else:
            return ExcelError.REF
    ym = _reg_matrix(known_y)
    if isinstance(ym, ExcelError):
        return ym
    y = ym[2]
    n = len(y)
    if known_x is None:
        return y, [[float(i + 1) for i in range(n)]], orient
    xm = _reg_matrix(known_x)
    if isinstance(xm, ExcelError):
        return xm
    rx, cx, x = xm
    if orient == "same":
        return y, [x], "row" if ry == 1 and cy > 1 else "col"
    if orient == "col":
        return y, [[x[i * cx + j] for i in range(rx)] for j in range(cx)], "col"
    return y, [x[i * cx : (i + 1) * cx] for i in range(rx)], "row"


def _independent(cols: list[list[float]], const: bool) -> list[bool]:
    """Which regressor columns LINEST keeps. Excel drops a column collinear with
    earlier ones (or, with a constant, a constant column); its coefficient is 0."""
    basis: list[list[float]] = []
    keep: list[bool] = []
    for col in cols:
        v = list(col)
        if const:
            m = sum(v) / len(v)
            v = [e - m for e in v]
        norm0 = math.sqrt(sum(e * e for e in col))
        for q in basis:
            d = sum(a * b for a, b in zip(q, v, strict=True))
            v = [a - d * b for a, b in zip(v, q, strict=True)]
        nrm = math.sqrt(sum(e * e for e in v))
        ok = nrm > 1e-12 * max(norm0, 1e-300)
        keep.append(ok)
        if ok:
            basis.append([e / nrm for e in v])
    return keep


def _linest_core(known_y: Any, known_x: Any, const: bool) -> dict[str, Any] | ExcelError:
    """Multi-regressor OLS on the independent regressors.

    Returns a dict: ``coeffs`` [m_1..m_k(, b)] with 0 for a dropped column,
    ``design`` (rows of kept regressors plus a 1 for the constant),
    ``red`` (coefficients of that design), ``keep``, ``cols``, ``orient``,
    ``y``, ``ss_total``, ``ss_residual``.
    """
    inp = _reg_inputs(known_y, known_x)
    if isinstance(inp, ExcelError):
        return inp
    y, cols, orient = inp
    n = len(y)
    keep = _independent(cols, const)
    kept = [c for c, k in zip(cols, keep, strict=True) if k]
    design = [[c[i] for c in kept] + ([1.0] if const else []) for i in range(n)]
    p = len(kept) + const
    if p == 0:
        red: list[float] = []
    else:
        if n < p:
            return ExcelError.NUM
        xtx = [[sum(r[a] * r[b] for r in design) for b in range(p)] for a in range(p)]
        xty = [sum(design[i][a] * y[i] for i in range(n)) for a in range(p)]
        sol = _solve_linear_system(xtx, xty)
        if isinstance(sol, ExcelError):
            return sol
        red = sol
    it = iter(red)
    coeffs = [next(it) if k else 0.0 for k in keep] + ([red[-1]] if const else [])
    predicted = [sum(r[a] * red[a] for a in range(p)) for r in design]
    mean_y = sum(y) / n
    # Excel's total sum of squares is about the mean only with a constant.
    ss_total = sum((v - mean_y) ** 2 for v in y) if const else sum(v * v for v in y)
    ss_residual = sum((y[i] - predicted[i]) ** 2 for i in range(n))
    return {
        "coeffs": coeffs,
        "design": design,
        "red": red,
        "keep": keep,
        "cols": cols,
        "orient": orient,
        "y": y,
        "ss_total": ss_total,
        "ss_residual": ss_residual,
    }


def _coefficient_row(fit: dict[str, Any], const: bool) -> list[float]:
    """[m_k, ..., m_1, b], with b 0 when there is no constant."""
    coeffs = fit["coeffs"]
    return [*reversed(coeffs[: len(fit["keep"])]), coeffs[-1] if const else 0.0]


def _linest_stats_matrix(fit: dict[str, Any], const: bool) -> list[list[Any]]:
    """The 5-row LINEST stats matrix (columns m_k..m_1, b). Without a constant,
    b is 0 and its standard error #N/A."""
    design, red, keep = fit["design"], fit["red"], fit["keep"]
    ss_total, ss_residual = fit["ss_total"], fit["ss_residual"]
    n, p = len(design), len(red)
    df = n - p
    se_red = [0.0] * p
    sigma2 = ss_residual / df if df > 0 else 0.0
    if p and df > 0:
        xtx = [[sum(r[a] * r[b] for r in design) for b in range(p)] for a in range(p)]
        for col in range(p):
            e = [0.0] * p
            e[col] = 1.0
            sol = _solve_linear_system([row[:] for row in xtx], e)
            if not isinstance(sol, ExcelError):
                se_red[col] = math.sqrt(max(sigma2 * sol[col], 0.0))
    it = iter(se_red)
    se: list[Any] = [next(it) if k else 0.0 for k in keep]
    width = len(keep) + 1
    r2 = 1 - ss_residual / ss_total if ss_total > 0 else 1.0
    df_reg = p - 1 if const else p
    if df == 0:
        f_stat: Any = ExcelError.NUM
    elif df_reg < 1:
        f_stat = ExcelError.NA
    elif ss_residual == 0:
        f_stat = math.inf
    else:
        f_stat = (ss_total - ss_residual) / df_reg / sigma2
    na: Any = ExcelError.NA

    def pair(a: Any, b: Any) -> list[Any]:
        return [a, b, *[na] * (width - 2)]

    return [
        _coefficient_row(fit, const),
        [*reversed(se), se_red[-1] if const else na],
        pair(r2, math.sqrt(sigma2)),
        pair(f_stat, df),
        pair(ss_total - ss_residual, ss_residual),
    ]


def LINEST(
    known_y: Vec,
    known_x: Vec | None = None,
    const: bool = True,
    stats: bool = False,
) -> Vec | ExcelError:
    """=LINEST(known_y, [known_x], [const], [stats]).

    Returns coefficients in Excel order (m_k, ..., m_1, b), b being 0 when
    ``const`` is FALSE. With ``stats=TRUE``, returns a 5-row stats matrix.
    """
    const = bool(const)  # a formula may pass 0 or 1
    fit = _linest_core(known_y, known_x, const)
    if isinstance(fit, ExcelError):
        return fit
    if not stats:
        row = _coefficient_row(fit, const)
        return Vec(row, cols=len(row))
    matrix = _linest_stats_matrix(fit, const)
    flat: list[Any] = []
    for row in matrix:
        flat.extend(row)
    return Vec(flat, cols=len(matrix[0]))


def LOGEST(
    known_y: Vec,
    known_x: Vec | None = None,
    const: bool = True,
    stats: bool = False,
) -> Vec | ExcelError:
    """=LOGEST(known_y, ...). LINEST on ln(y); intercept exponentiated.

    The fitted model is y = b · m_1^x_1 · m_2^x_2 · ...; coefficients are
    the multiplicative factors ``m_i = exp(slope_i)`` and ``b = exp(intercept)``.
    """
    log_y = _log_like(known_y)
    if isinstance(log_y, ExcelError):
        return log_y
    raw = LINEST(log_y, known_x, const, stats)
    if isinstance(raw, ExcelError):
        return raw
    # Coefficients live in row 1 of the result; exponentiate them.
    if not stats:
        exp = [math.exp(c) if isinstance(c, (int, float)) else c for c in raw.data]
        return Vec(exp, cols=raw.cols)  # one row, as LINEST's
    # 5xp stats matrix: row 1 (first p elements) gets exp.
    cols = raw.cols or len(raw.data)
    out = list(raw.data)
    for i in range(cols):
        v = out[i]
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[i] = math.exp(v)
    return Vec(out, cols=cols)


def _log_like(known_y: Any) -> Vec | ExcelError:
    """ln(known_y), keeping its shape; a value <= 0 is #NUM!."""
    m = _reg_matrix(known_y)
    if isinstance(m, ExcelError):
        return m
    rows, cols, y = m
    if any(v <= 0 for v in y):
        return ExcelError.NUM
    return Vec([math.log(v) for v in y], cols=cols if rows > 1 or cols > 1 else None)


def TREND(
    known_y: Vec,
    known_x: Vec | None = None,
    new_x: Any = None,
    const: bool = True,
) -> Any:
    """=TREND(known_y, [known_x], [new_x], [const]).

    Predicts y at each point of ``new_x`` (default ``known_x``) with the
    LINEST model. ``new_x`` is laid out as ``known_x``: with one regressor
    each element is a point and the result takes its shape.
    """
    const = bool(const)  # a formula may pass 0 or 1
    fit = _linest_core(known_y, known_x, const)
    if isinstance(fit, ExcelError):
        return fit
    coeffs, k, orient = fit["coeffs"], len(fit["keep"]), fit["orient"]
    if new_x is None:
        if known_x is None:
            new_x = Vec(fit["cols"][0], cols=len(fit["y"]) if orient == "row" else None)
        else:
            new_x = known_x
    nm = _reg_matrix(new_x)
    if isinstance(nm, ExcelError):
        return nm
    rows, cols, x = nm
    if k == 1:
        out = [_predict(coeffs, [v], const) for v in x]
        if rows == 1 and cols == 1:
            return out[0]
        return Vec(out, cols=cols)
    if orient == "col":
        if cols != k:
            return ExcelError.REF
        return Vec(
            [_predict(coeffs, x[i * cols : (i + 1) * cols], const) for i in range(rows)],
            cols=1,
        )
    if rows != k:
        return ExcelError.REF
    return Vec(
        [_predict(coeffs, [x[j * cols + i] for j in range(rows)], const) for i in range(cols)],
        cols=cols,
    )


def _predict(coeffs: list[float], x_row: list[float], const: bool) -> float:
    """Predict y given coefficients [m_1, ..., m_k, b] and a regressor row."""
    if const:
        return coeffs[-1] + sum(coeffs[i] * x_row[i] for i in range(len(x_row)))
    return sum(coeffs[i] * x_row[i] for i in range(len(x_row)))


def GROWTH(
    known_y: Vec,
    known_x: Vec | None = None,
    new_x: Any = None,
    const: bool = True,
) -> Any:
    """=GROWTH(known_y, ...). Exponential model: y = b · m^x.

    Same shape rules as TREND; predicts via ``exp(LINEST(ln(y))·x_row)``.
    """
    log_y = _log_like(known_y)
    if isinstance(log_y, ExcelError):
        return log_y
    pred = TREND(log_y, known_x, new_x, const)
    if isinstance(pred, ExcelError):
        return pred
    if isinstance(pred, Vec):
        return Vec(
            [math.exp(v) if isinstance(v, (int, float)) else v for v in pred.data],
            cols=pred.cols,
        )
    if isinstance(pred, (int, float)):
        return math.exp(pred)
    return pred


def FREQUENCY(data_array: Vec | float, bins_array: Vec | float) -> Vec | ExcelError:
    """=FREQUENCY(data_array, bins_array) -> a vertical array of counts of how
    many values in ``data_array`` fall into each interval defined by
    ``bins_array``.

    The result has one more element than ``bins_array``: element 0 counts
    values ``<= bins[0]``, element i counts ``bins[i-1] < x <= bins[i]``, and
    the final element counts values greater than the last bin. Non-numeric
    entries in either argument are ignored (Excel rule). With spill enabled
    the result column lays itself out down the sheet.
    """
    data = _vec_data(data_array)
    bins = _vec_data(bins_array)
    if not bins:
        return Vec([float(len(data))])
    n = len(bins)
    # Intervals come from the bins in ascending order; each count goes back
    # to its bin's position, so unsorted bins match Excel (`arr-2`).
    order = sorted(range(n), key=bins.__getitem__)
    edges = [bins[i] for i in order]
    counts = [0] * (n + 1)
    for x in data:
        k = bisect.bisect_left(edges, x)
        counts[order[k] if k < n else n] += 1
    return Vec([float(c) for c in counts])


# -- Tier 4: D-functions (database queries) --
#
# Database is a 2D Vec (cells row-major; cols carries the width). The
# first row is the header. ``field`` may be a column name (case-insensitive)
# or a 1-based column index. ``criteria`` is a 2D Vec where the first
# row names the column to filter; subsequent rows are clauses. Within a
# row, predicates are ANDed; across rows, ORed -- standard Excel
# semantics.


def _vec_table(v: Vec) -> tuple[list[str | None], list[list[Any]]] | ExcelError:
    """Split a 2D Vec into (header, rows)."""
    cols = v.cols
    data = list(v.data)
    if not cols or cols <= 0 or len(data) < cols:
        return ExcelError.VALUE
    # A header names its column by its displayed text; an error names none.
    header = [None if isinstance(h, ExcelError) else str(_to_string(h)) for h in data[:cols]]
    body: list[list[Any]] = []
    for i in range(cols, len(data), cols):
        body.append(data[i : i + cols])
    return header, body


def _resolve_field(header: list[str | None], field: Any) -> int | ExcelError:
    # A logical field is an index (TRUE is 1); text matches a header's text.
    if isinstance(field, (int, float)):
        idx = int(field) - 1
        if 0 <= idx < len(header):
            return idx
        return ExcelError.VALUE
    if field is None or isinstance(field, ExcelError):
        return ExcelError.VALUE
    name = str(field).strip().lower()
    for i, h in enumerate(header):
        if h is not None and h.strip().lower() == name:
            return i
    return ExcelError.VALUE


def _d_criterion(cval: Any) -> Any:
    """A database criterion: plain text matches cells that begin with it."""
    pred = _parse_criteria(cval)
    if not isinstance(cval, str) or isinstance(pred, _NumCriterion):
        return pred
    s = cval.strip()
    if s[:1] in ("<", ">", "=") or _special_criterion(s) is not None:
        return pred
    return _parse_criteria(s + "*")


def _row_matches_criteria(
    row: list[Any],
    db_header: list[str | None],
    crit_header: list[str | None],
    crit_rows: list[list[Any]],
) -> bool:
    """OR over criteria rows; AND across populated cells within a row."""
    if not crit_rows:
        return True
    for clause in crit_rows:
        ok = True
        for j, cval in enumerate(clause):
            if cval is None or (isinstance(cval, str) and cval == ""):
                continue
            col_name = crit_header[j]
            try:
                db_idx = _resolve_field(db_header, col_name)
            except Exception:  # noqa: BLE001 -- defensive against malformed criteria
                ok = False
                break
            if isinstance(db_idx, ExcelError):
                ok = False
                break
            pred = _d_criterion(cval)
            if not pred(row[db_idx]):
                ok = False
                break
        if ok:
            return True
    return False


def _d_collect(
    database: Vec, field: Any, criteria: Vec, skip_errors: bool = False
) -> list[Any] | ExcelError:
    """Return the field values from rows passing the criteria.

    An error in a row the criteria do not match is skipped, as in Excel
    (`db-1`, `db-2` in docs/dev/excel-check.md). One in the header or the
    criteria propagates, and so does one in a matched row's field unless
    ``skip_errors``. An error in the criteria is a value to match, not a
    result.
    """
    cols = database.cols or 0
    err = first_error(*database.data[:cols])
    if err:
        return err
    db = _vec_table(database)
    if isinstance(db, ExcelError):
        return db
    db_header, db_body = db
    if not db_body:
        return ExcelError.VALUE  # a header with no records
    cr = _vec_table(criteria)
    if isinstance(cr, ExcelError):
        return cr
    crit_header, crit_body = cr
    field_idx = _resolve_field(db_header, field)
    if isinstance(field_idx, ExcelError):
        return field_idx
    vals = [
        row[field_idx]
        for row in db_body
        if _row_matches_criteria(row, db_header, crit_header, crit_body)
    ]
    return vals if skip_errors else first_error(*vals) or vals


def _d_numerics(database: Vec, field: Any, criteria: Vec) -> list[float] | ExcelError:
    vals = _d_collect(database, field, criteria)
    if isinstance(vals, ExcelError):
        return vals
    return [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]


def DSUM(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    return sum(nums)


def DAVERAGE(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    if not nums:
        return ExcelError.DIV0
    return sum(nums) / len(nums)


def DCOUNT(database: Vec, field: Any, criteria: Vec) -> int | ExcelError:
    # Counts numbers, so an error in a matched row is not counted (`db-4`).
    vals = _d_collect(database, field, criteria, skip_errors=True)
    if isinstance(vals, ExcelError):
        return vals
    return sum(1 for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool))


def DCOUNTA(database: Vec, field: Any, criteria: Vec) -> int | ExcelError:
    # An error in a matched row counts as a non-blank cell.
    vals = _d_collect(database, field, criteria, skip_errors=True)
    if isinstance(vals, ExcelError):
        return vals
    return sum(1 for v in vals if v is not None and not (isinstance(v, str) and v == ""))


def DGET(database: Vec, field: Any, criteria: Vec) -> Any:
    vals = _d_collect(database, field, criteria)
    if isinstance(vals, ExcelError):
        return vals
    if len(vals) == 0:
        return ExcelError.VALUE
    if len(vals) > 1:
        return ExcelError.NUM
    return vals[0]


def DMAX(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    return max(nums) if nums else 0.0


def DMIN(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    return min(nums) if nums else 0.0


def DPRODUCT(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    if not nums:
        return 0.0  # no matching numbers
    p = 1.0
    for v in nums:
        p *= v
    return p


def DSTDEV(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    if len(nums) < 2:
        return ExcelError.DIV0
    return statistics.stdev(nums)


def DSTDEVP(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    if not nums:
        return ExcelError.DIV0
    return statistics.pstdev(nums)


def DVAR(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    if len(nums) < 2:
        return ExcelError.DIV0
    return statistics.variance(nums)


def DVARP(database: Vec, field: Any, criteria: Vec) -> float | ExcelError:
    nums = _d_numerics(database, field, criteria)
    if isinstance(nums, ExcelError):
        return nums
    if not nums:
        return ExcelError.DIV0
    return statistics.pvariance(nums)


# -- Excel 365 reshape / 2D array functions (Phase 3 of 2D-Vec) --
#
# These rely on `Vec.cols` carrying shape end-to-end (Phases 1-2). A 1D
# Vec is treated as a column vector of shape (n, 1).


def _shape(v: Vec) -> tuple[int, int]:
    return v.shape


def TRANSPOSE(rng: Vec) -> Vec:
    """=TRANSPOSE(rng). Swap rows and columns of a 2D Vec.

    A 1D Vec (shape n×1) becomes a 1D Vec interpreted as 1×n (cols=n).
    """
    rng = _as_vec(rng)
    rows, cols = _shape(rng)
    if not rng.is_2d:
        # Column vector -> row vector.
        return Vec(list(rng.data), cols=rows)
    out: list[Any] = []
    for j in range(cols):
        for i in range(rows):
            out.append(rng.data[i * cols + j])
    return Vec(out, cols=rows)


def _normalize_indices(args: tuple[Any, ...], dim: int) -> list[int] | ExcelError:
    """Flatten/coerce indices, accept Vec/list of indices. Negative is from end."""
    out: list[int] = []
    for a in args:
        if isinstance(a, Vec):
            for v in a.data:
                if not isinstance(v, (int, float)) or isinstance(v, bool):
                    return ExcelError.VALUE
                out.append(int(v))
        elif isinstance(a, (int, float)) and not isinstance(a, bool):
            out.append(int(a))
        else:
            return ExcelError.VALUE
    resolved: list[int] = []
    for k in out:
        if k == 0:
            return ExcelError.VALUE
        idx = k - 1 if k > 0 else dim + k  # negative from end
        if not 0 <= idx < dim:
            return ExcelError.VALUE
        resolved.append(idx)
    return resolved


def CHOOSEROWS(rng: Vec, *indices: Any) -> Vec | ExcelError:
    """=CHOOSEROWS(rng, row1, row2, ...). 1-based; negative counts from end."""
    rng = _as_vec(rng)
    rows, cols = _shape(rng)
    idx = _normalize_indices(indices, rows)
    if isinstance(idx, ExcelError):
        return idx
    if not idx:
        return ExcelError.VALUE
    out: list[Any] = []
    for i in idx:
        if rng.is_2d:
            out.extend(rng.data[i * cols : (i + 1) * cols])
        else:
            out.append(rng.data[i])
    return Vec(out, cols=cols if rng.is_2d else None)


def CHOOSECOLS(rng: Vec, *indices: Any) -> Vec | ExcelError:
    """=CHOOSECOLS(rng, col1, col2, ...). 1-based; negative counts from end."""
    rng = _as_vec(rng)
    rows, cols = _shape(rng)
    idx = _normalize_indices(indices, cols)
    if isinstance(idx, ExcelError):
        return idx
    if not idx:
        return ExcelError.VALUE
    out: list[Any] = []
    if not rng.is_2d:
        # 1D shape is (n, 1); only col index 1 (idx 0) is valid -- already
        # checked by _normalize_indices. Result is the original column.
        return Vec(list(rng.data))
    for i in range(rows):
        for j in idx:
            out.append(rng.data[i * cols + j])
    return Vec(out, cols=len(idx))


def TOROW(rng: Vec, ignore: int = 0, scan_by_column: int = 0) -> Vec | ExcelError:
    """=TOROW(rng, [ignore], [scan_by_column]).

    ignore: 0 keep all, 1 skip blanks, 2 skip errors, 3 skip both.
    scan_by_column: 0 row-major (default), 1 column-major.
    """
    rng = _as_vec(rng)
    if int(ignore) not in (0, 1, 2, 3):
        return ExcelError.VALUE
    skip_blank = bool(int(ignore) & 1)
    skip_error = bool(int(ignore) & 2)
    rows, cols = _shape(rng)
    if int(scan_by_column) and rng.is_2d:
        flat = [rng.data[i * cols + j] for j in range(cols) for i in range(rows)]
    else:
        flat = list(rng.data)
    out: list[Any] = []
    for v in flat:
        if skip_blank and (v is None or (isinstance(v, str) and v == "")):
            continue
        if skip_error and isinstance(v, ExcelError):
            continue
        out.append(v)
    return Vec(out, cols=len(out) if out else 1)


def TOCOL(rng: Vec, ignore: int = 0, scan_by_column: int = 0) -> Vec | ExcelError:
    """=TOCOL(rng, [ignore], [scan_by_column]). Result is a column (1D Vec)."""
    row = TOROW(rng, ignore, scan_by_column)
    if isinstance(row, ExcelError):
        return row
    return Vec(list(row.data))  # 1D = column vector


def _wrap(vec: Vec, count: int, pad: Any, by_row: bool) -> Vec | ExcelError:
    for a in (vec, count):
        if isinstance(a, ExcelError):
            return a  # `pad` may be an error: it is a value to pad with
    vec = _as_vec(vec)
    n = int(count)
    if n < 1:
        return ExcelError.NUM
    flat = list(vec.data)
    total = len(flat)
    if total == 0:
        return ExcelError.VALUE
    if _array_too_big((total + n - 1) // n, n):
        return ExcelError.NUM
    if by_row:
        n_rows = (total + n - 1) // n
        out: list[Any] = []
        for i in range(n_rows):
            chunk = flat[i * n : (i + 1) * n]
            if len(chunk) < n:
                chunk = chunk + [pad] * (n - len(chunk))
            out.extend(chunk)
        return Vec(out, cols=n)
    # by column
    n_cols = (total + n - 1) // n
    out_grid: list[list[Any]] = [[pad] * n_cols for _ in range(n)]
    for k, v in enumerate(flat):
        col = k // n
        row = k % n
        out_grid[row][col] = v
    flat_out: list[Any] = []
    for r in out_grid:
        flat_out.extend(r)
    return Vec(flat_out, cols=n_cols)


def WRAPROWS(vec: Vec, wrap_count: int, pad: Any = None) -> Vec | ExcelError:
    """=WRAPROWS(vec, wrap_count, [pad]). Reshape into rows of length wrap_count."""
    return _wrap(vec, wrap_count, pad if pad is not None else ExcelError.NA, by_row=True)


def WRAPCOLS(vec: Vec, wrap_count: int, pad: Any = None) -> Vec | ExcelError:
    """=WRAPCOLS(vec, wrap_count, [pad]). Reshape into columns of length wrap_count."""
    return _wrap(vec, wrap_count, pad if pad is not None else ExcelError.NA, by_row=False)


def EXPAND(rng: Vec, rows: int, columns: int | None = None, pad: Any = None) -> Vec | ExcelError:
    """=EXPAND(rng, rows, [cols], [pad]). Pad rng to (rows, cols) with pad."""
    rng = _as_vec(rng)
    src_rows, src_cols = _shape(rng)
    target_rows = int(rows)
    target_cols = int(columns) if columns is not None else src_cols
    if target_rows < src_rows or target_cols < src_cols:
        return ExcelError.VALUE
    if target_rows < 1 or target_cols < 1 or _array_too_big(target_rows, target_cols):
        return ExcelError.NUM
    p = pad if pad is not None else ExcelError.NA
    out: list[Any] = []
    for i in range(target_rows):
        for j in range(target_cols):
            if i < src_rows and j < src_cols:
                if rng.is_2d:
                    out.append(rng.data[i * src_cols + j])
                else:
                    out.append(rng.data[i])  # 1D src col = src_cols=1, j must be 0
            else:
                out.append(p)
    return Vec(out, cols=target_cols)


def TAKE(rng: Vec, rows: int, columns: int | None = None) -> Vec | ExcelError:
    """=TAKE(rng, rows, [cols]). Take first ``rows`` (or last if negative) rows;
    same for cols (defaults to all columns)."""
    rng = _as_vec(rng)
    src_rows, src_cols = _shape(rng)
    nr = int(rows)
    nc = int(columns) if columns is not None else src_cols
    if nr == 0 or nc == 0:
        return ExcelError.CALC  # an empty array
    row_range = range(nr) if nr > 0 else range(src_rows + nr, src_rows)
    col_range = range(nc) if nc > 0 else range(src_cols + nc, src_cols)
    rows_keep = [i for i in row_range if 0 <= i < src_rows]
    cols_keep = [j for j in col_range if 0 <= j < src_cols]
    if not rows_keep or not cols_keep:
        return ExcelError.CALC
    out: list[Any] = []
    for i in rows_keep:
        for j in cols_keep:
            if rng.is_2d:
                out.append(rng.data[i * src_cols + j])
            else:
                out.append(rng.data[i])
    return Vec(out, cols=len(cols_keep))


def DROP(rng: Vec, rows: int, columns: int | None = None) -> Vec | ExcelError:
    """=DROP(rng, rows, [cols]). Drop first ``rows`` (or last if negative);
    same for cols (defaults to drop none)."""
    rng = _as_vec(rng)
    src_rows, src_cols = _shape(rng)
    dr = int(rows)
    dc = int(columns) if columns is not None else 0
    keep_rows = list(range(dr, src_rows)) if dr >= 0 else list(range(0, src_rows + dr))
    keep_cols = list(range(dc, src_cols)) if dc >= 0 else list(range(0, src_cols + dc))
    if not keep_rows or not keep_cols:
        return ExcelError.CALC
    out: list[Any] = []
    for i in keep_rows:
        for j in keep_cols:
            if rng.is_2d:
                out.append(rng.data[i * src_cols + j])
            else:
                out.append(rng.data[i])
    return Vec(out, cols=len(keep_cols))


def VSTACK(*ranges: Any) -> Vec | ExcelError:
    """=VSTACK(rng1, rng2, ...). Stack vertically. Mismatched widths
    pad with #N/A to the widest."""
    if not ranges:
        return ExcelError.VALUE
    grids: list[tuple[int, int, list[Any]]] = []
    for r in map(_as_vec, ranges):
        rows, cols = _shape(r)
        grids.append((rows, cols, list(r.data)))
    max_cols = max(g[1] for g in grids)
    out: list[Any] = []
    for rows, cols, data in grids:
        for i in range(rows):
            if cols == 1 and not isinstance(ranges[grids.index((rows, cols, data))], Vec):
                pass
            row = data[i * cols : (i + 1) * cols] if cols > 1 else [data[i]]
            if len(row) < max_cols:
                row = row + [ExcelError.NA] * (max_cols - len(row))
            out.extend(row)
    total_rows = sum(g[0] for g in grids)
    return Vec(out, cols=max_cols if total_rows * max_cols == len(out) else max_cols)


def HSTACK(*ranges: Any) -> Vec | ExcelError:
    """=HSTACK(rng1, rng2, ...). Stack horizontally. Mismatched heights
    pad with #N/A to the tallest."""
    if not ranges:
        return ExcelError.VALUE
    grids: list[tuple[int, int, list[Any]]] = []
    for r in map(_as_vec, ranges):
        rows, cols = _shape(r)
        grids.append((rows, cols, list(r.data)))
    max_rows = max(g[0] for g in grids)
    total_cols = sum(g[1] for g in grids)
    out: list[Any] = []
    for i in range(max_rows):
        for rows, cols, data in grids:
            if i < rows:
                if cols == 1 and rows == len(data):
                    out.append(data[i])
                else:
                    out.extend(data[i * cols : (i + 1) * cols])
            else:
                out.extend([ExcelError.NA] * cols)
    return Vec(out, cols=total_cols)


# -- Engineering: comparison --


def DELTA(a: float, b: float = 0.0) -> int:
    """=DELTA(n1, [n2]) -> 1 if the two numbers are equal, else 0 (Kronecker)."""
    return 1 if float(a) == float(b) else 0


def GESTEP(number: float, step: float = 0.0) -> int:
    """=GESTEP(number, [step]) -> 1 if number >= step, else 0."""
    return 1 if float(number) >= float(step) else 0


# -- Numeral conversion --

_BASE_DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

_ROMAN_VALUE = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


_ROMAN_CHARS = "MDCLXVI"
_ROMAN_VALUES = (1000, 500, 100, 50, 10, 5, 1)


def ROMAN(number: int, form: Any = 0) -> str | ExcelError:
    """=ROMAN(number, [form]) -> a Roman numeral for 0..3999. ``form`` 0
    (or TRUE) is classic; 1 to 4 are ever more concise (4, or FALSE, is
    simplified): 499 is CDXCIX, LDVLIV, XDIX, VDIV, ID.

    Ported from LibreOffice's `ScRoman`, written to match Excel.
    """
    n = int(float(number))
    if isinstance(form, bool):
        mode = 0 if form else 4
    elif form is None:
        mode = 0
    elif isinstance(form, str) and parse_number(form) is None:
        return ExcelError.VALUE
    else:
        mode = int(float(form))
    if not 0 <= n <= 3999 or not 0 <= mode <= 4:
        return ExcelError.VALUE
    out: list[str] = []
    last = len(_ROMAN_VALUES) - 1
    for i in range(last // 2 + 1):
        idx = 2 * i
        digit = n // _ROMAN_VALUES[idx]
        if digit % 5 == 4:
            idx2 = idx - 1 if digit == 4 else idx - 2
            steps = 0
            while steps < mode and idx < last:
                steps += 1
                if _ROMAN_VALUES[idx2] - _ROMAN_VALUES[idx + 1] <= n:
                    idx += 1
                else:
                    steps = mode
            out.append(_ROMAN_CHARS[idx] + _ROMAN_CHARS[idx2])
            n += _ROMAN_VALUES[idx] - _ROMAN_VALUES[idx2]
        else:
            if digit > 4:
                out.append(_ROMAN_CHARS[idx - 1])
            out.append(_ROMAN_CHARS[idx] * (digit % 5))
            n %= _ROMAN_VALUES[idx]
    return "".join(out)


def ARABIC(text: str) -> int | ExcelError:
    """=ARABIC(roman) -> integer value of a Roman numeral. Lenient about
    form (mirrors Excel); a leading '-' negates."""
    s = _text(text).strip().upper()
    if s == "":
        return 0
    neg = s[0] == "-"
    if neg:
        s = s[1:]
    if len(s) > 255:
        return ExcelError.VALUE
    total = 0
    prev = 0
    for ch in reversed(s):
        v = _ROMAN_VALUE.get(ch)
        if v is None:
            return ExcelError.VALUE
        if v < prev:
            total -= v
        else:
            total += v
            prev = v
    return -total if neg else total


def BASE(number: int, radix: int, min_length: int = _NO_PLACES) -> str | ExcelError:
    """=BASE(number, radix, [min_length]) -> number as a string in radix 2..36.
    Excel writes 0 as "0" only when min_length is omitted: BASE(0,2,0) is ""."""
    n = int(number)
    r = int(radix)
    omitted = min_length is _NO_PLACES
    ml = 0 if omitted or min_length is None else int(min_length)
    # Sign is checked before truncation: BASE(-0.5,2) is #NUM!, not "0".
    if number < 0 or n >= 2**53:
        return ExcelError.NUM
    if r < 2 or r > 36:
        return ExcelError.NUM
    if ml < 0 or (not omitted and min_length is not None and min_length < 0) or ml > 255:
        return ExcelError.NUM
    if n == 0:
        s = "0" if omitted else ""
    else:
        s = ""
        while n:
            s = _BASE_DIGITS[n % r] + s
            n //= r
    return s.rjust(ml, "0")


def DECIMAL(text: str, radix: int) -> int | ExcelError:
    """=DECIMAL(text, radix) -> integer value of a radix 2..36 string."""
    r = int(radix)
    if r < 2 or r > 36:
        return ExcelError.NUM
    # Excel ignores leading spaces only; text over 255 characters is #VALUE!.
    s = _text(text).lstrip(" ").upper()
    if len(s) > 255:
        return ExcelError.VALUE
    if s == "":
        return 0
    val = 0
    for ch in s:
        d = _BASE_DIGITS.find(ch)
        if d < 0 or d >= r:
            return ExcelError.NUM
        val = val * r + d
    return val


# -- Engineering: complex numbers --
#
# Excel encodes complex numbers as text ("a+bi" or "a+bj"). The IM* family
# parses that text, computes with Python's complex type, and re-formats.
# Results are emitted with the "i" suffix (Excel's default); j-suffix
# propagation from inputs is not tracked.


def _fmt_num(x: float) -> str:
    """A complex part as Excel writes it: :func:`number_text`."""
    return number_text(x)


def _fmt_complex(z: complex, suffix: str = "i") -> str:
    re_ = z.real if z.real != 0 else 0.0
    im = z.imag if z.imag != 0 else 0.0
    if im == 0:
        return _fmt_num(re_)
    if re_ == 0:
        if im == 1:
            return suffix
        if im == -1:
            return "-" + suffix
        return _fmt_num(im) + suffix
    sign = "+" if im > 0 else "-"
    coef = "" if abs(im) == 1 else _fmt_num(abs(im))
    return f"{_fmt_num(re_)}{sign}{coef}{suffix}"


def _parse_complex(v: Any) -> complex | ExcelError:
    """Parse an Excel complex string (or a bare number) into a complex."""
    if isinstance(v, bool):
        return ExcelError.VALUE
    if v is None:
        return 0j  # a blank cell reads as 0
    if isinstance(v, (int, float)):
        return complex(float(v), 0.0)
    if not isinstance(v, str):
        return ExcelError.VALUE
    s = v.strip()
    if s == "":
        return ExcelError.NUM
    suffix = ""
    if s[-1] in ("i", "j"):
        suffix = s[-1]
        s = s[:-1]
    try:
        if not suffix:
            return complex(float(s), 0.0)
        # Body holds real and imaginary parts; split on the last sign that
        # is not part of an exponent and not a leading sign.
        split = None
        for i in range(1, len(s)):
            if s[i] in "+-" and s[i - 1] not in "eE":
                split = i
        if split is None:
            real_str, imag_str = "", s
        else:
            real_str, imag_str = s[:split], s[split:]
        real = 0.0 if real_str == "" else float(real_str)
        if imag_str in ("", "+"):
            imag = 1.0
        elif imag_str == "-":
            imag = -1.0
        else:
            imag = float(imag_str)
        return complex(real, imag)
    except ValueError:
        return ExcelError.NUM


def COMPLEX(real: float, imag: float, suffix: str = "i") -> str | ExcelError:
    """=COMPLEX(real, imaginary, [suffix]) -> complex number as text."""
    suf = "i" if suffix is None or suffix == "" else str(suffix)  # Excel: blank is "i"
    if suf not in ("i", "j"):
        return ExcelError.VALUE
    return _fmt_complex(complex(float(real), float(imag)), suf)


def _im_unary(inumber: Any, fn: Callable[[complex], complex]) -> str | ExcelError:
    z = _parse_complex(inumber)
    if isinstance(z, ExcelError):
        return z
    try:
        w = fn(z)
    except ZeroDivisionError:
        return ExcelError.NUM  # Excel: IMCOT(0), IMCSC(0) are #NUM!
    return _fmt_complex(w)


def IMREAL(inumber: Any) -> float | ExcelError:
    z = _parse_complex(inumber)
    return z.real if not isinstance(z, ExcelError) else z


def IMAGINARY(inumber: Any) -> float | ExcelError:
    z = _parse_complex(inumber)
    return z.imag if not isinstance(z, ExcelError) else z


def IMABS(inumber: Any) -> float | ExcelError:
    z = _parse_complex(inumber)
    return abs(z) if not isinstance(z, ExcelError) else z


def IMARGUMENT(inumber: Any) -> float | ExcelError:
    z = _parse_complex(inumber)
    if isinstance(z, ExcelError):
        return z
    if z == 0:
        return ExcelError.DIV0
    return cmath.phase(z)


def IMCONJUGATE(inumber: Any) -> str | ExcelError:
    z = _parse_complex(inumber)
    if isinstance(z, ExcelError):
        return z
    # Excel keeps the input's "j" suffix here.
    j = isinstance(inumber, str) and inumber.strip().endswith("j")
    return _fmt_complex(z.conjugate(), "j" if j else "i")


def IMSUM(*args: Any) -> str | ExcelError:
    total = 0j
    for a in args:
        z = _parse_complex(a)
        if isinstance(z, ExcelError):
            return z
        total += z
    return _fmt_complex(total)


def IMSUB(a: Any, b: Any) -> str | ExcelError:
    za, zb = _parse_complex(a), _parse_complex(b)
    if isinstance(za, ExcelError):
        return za
    if isinstance(zb, ExcelError):
        return zb
    return _fmt_complex(za - zb)


def IMPRODUCT(*args: Any) -> str | ExcelError:
    total = 1 + 0j
    for a in args:
        z = _parse_complex(a)
        if isinstance(z, ExcelError):
            return z
        total *= z
    return _fmt_complex(total)


def IMDIV(a: Any, b: Any) -> str | ExcelError:
    za, zb = _parse_complex(a), _parse_complex(b)
    if isinstance(za, ExcelError):
        return za
    if isinstance(zb, ExcelError):
        return zb
    if zb == 0:
        return ExcelError.NUM
    return _fmt_complex(za / zb)


def IMPOWER(inumber: Any, number: float) -> str | ExcelError:
    z = _parse_complex(inumber)
    if isinstance(z, ExcelError):
        return z
    return _fmt_complex(z ** float(number))


def IMSQRT(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.sqrt)


def IMEXP(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.exp)


def IMLN(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.log)


def IMLOG10(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.log10)


def IMLOG2(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, lambda z: cmath.log(z) / math.log(2))


def IMSIN(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.sin)


def IMCOS(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.cos)


def IMTAN(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.tan)


def IMSINH(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.sinh)


def IMCOSH(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, cmath.cosh)


def IMSEC(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, lambda z: 1 / cmath.cos(z))


def IMCSC(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, lambda z: 1 / cmath.sin(z))


def IMCOT(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, lambda z: cmath.cos(z) / cmath.sin(z))


def IMSECH(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, lambda z: 1 / cmath.cosh(z))


def IMCSCH(inumber: Any) -> str | ExcelError:
    return _im_unary(inumber, lambda z: 1 / cmath.sinh(z))


# -- Statistical: fringe --


def FISHER(x: float) -> float | ExcelError:
    """=FISHER(x) -> Fisher transform atanh(x); -1 < x < 1."""
    xf = float(x)
    if xf <= -1 or xf >= 1:
        return ExcelError.NUM
    return 0.5 * math.log((1 + xf) / (1 - xf))


def FISHERINV(y: float) -> float:
    """=FISHERINV(y) -> inverse Fisher transform tanh(y)."""
    return math.tanh(float(y))


def TRIMMEAN(rng: Vec | float, percent: float) -> float | ExcelError:
    """=TRIMMEAN(array, percent) -> mean after trimming the top/bottom
    fraction. The trim count is floored to an even integer, split evenly."""
    p = float(percent)
    if p < 0 or p >= 1:
        return ExcelError.NUM
    data = sorted(_vec_data(rng))
    if not data:
        return ExcelError.NUM
    n = len(data)
    k = int(n * p)
    k -= k % 2  # floor to even
    trim = k // 2
    kept = data[trim : n - trim] if trim else data
    return sum(kept) / len(kept)


# -- Date: international weekend variants --

_WEEKEND_CODES: dict[int, set[int]] = {
    1: {5, 6},
    2: {6, 0},
    3: {0, 1},
    4: {1, 2},
    5: {2, 3},
    6: {3, 4},
    7: {4, 5},
    11: {6},
    12: {0},
    13: {1},
    14: {2},
    15: {3},
    16: {4},
    17: {5},
}


# 9999-12-31, Excel's last date. A day count past it is #NUM!.
_LAST_SERIAL = 2958465


def _weekend_set(weekend: Any) -> set[int] | ExcelError:
    """Resolve a NETWORKDAYS.INTL/WORKDAY.INTL weekend spec to a set of
    Python weekday indices (Mon=0..Sun=6) that are non-working."""
    if weekend is None:
        return ExcelError.NUM  # a blank cell is code 0; an omitted weekend arrives as 1
    if isinstance(weekend, str):
        m = weekend.strip()
        if len(m) != 7 or any(c not in "01" for c in m):
            return ExcelError.VALUE
        return {i for i, c in enumerate(m) if c == "1"}
    try:
        code = int(weekend)
    except (TypeError, ValueError):
        return ExcelError.VALUE
    if code not in _WEEKEND_CODES:
        return ExcelError.NUM
    return set(_WEEKEND_CODES[code])


def _holiday_serials(holidays: Any) -> set[int] | ExcelError:
    """The holiday days. Blanks are skipped; a logical or non-date text is
    #VALUE! and a negative date #NUM!, as in Excel."""
    out: set[int] = set()
    for v in holidays.data if isinstance(holidays, Vec) else (holidays,):
        if v is None:
            continue
        if isinstance(v, ExcelError):
            return v
        if isinstance(v, str):
            t = v.strip()
            v = parse_number(t)
            if v is None:
                v = parse_date(t)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return ExcelError.VALUE
        if v < 0:
            return ExcelError.NUM
        out.add(int(v))
    return out


def _workday_date(x: Any) -> int | ExcelError:
    """A start or end date as a whole day; a logical is #VALUE!."""
    if isinstance(x, bool):
        return ExcelError.VALUE
    d = float(x)
    if not 0 <= d <= _LAST_SERIAL:
        return ExcelError.NUM
    return int(d)


def NETWORKDAYS_INTL(
    start: float, end: float, weekend: Any = 1, holidays: Any = None
) -> int | ExcelError:
    """=NETWORKDAYS.INTL(start, end, [weekend], [holidays]). Weekend is a
    code (1-7, 11-17) or a 7-char Mon..Sun 0/1 mask. Negative if end<start."""
    s, e = _workday_date(start), _workday_date(end)
    if isinstance(s, ExcelError):
        return s
    if isinstance(e, ExcelError):
        return e
    ws = _weekend_set(weekend)
    if isinstance(ws, ExcelError):
        return ws
    hol = _holiday_serials(holidays)
    if isinstance(hol, ExcelError):
        return hol
    sign = 1
    if e < s:
        s, e = e, s
        sign = -1
    n = sum(1 for d in range(s, e + 1) if _serial_weekday(d) not in ws and d not in hol)
    return sign * n


def WORKDAY_INTL(
    start: float, days: int, weekend: Any = 1, holidays: Any = None
) -> float | ExcelError:
    """=WORKDAY.INTL(start, days, [weekend], [holidays]). Serial of the date
    `days` working days from start, honouring the weekend spec and holidays."""
    cur = _workday_date(start)
    if isinstance(cur, ExcelError):
        return cur
    if isinstance(days, bool):
        return ExcelError.VALUE
    ws = _weekend_set(weekend)
    if isinstance(ws, ExcelError):
        return ws
    if len(ws) == 7:
        return ExcelError.VALUE  # no working day to land on
    hol = _holiday_serials(holidays)
    if isinstance(hol, ExcelError):
        return hol
    remaining = math.floor(float(days))  # -0.5 days is one day back
    if abs(remaining) > _LAST_SERIAL:
        return ExcelError.NUM
    step = 1 if remaining >= 0 else -1
    while remaining != 0:
        cur += step
        if not 0 <= cur <= _LAST_SERIAL:
            return ExcelError.NUM
        if _serial_weekday(cur) not in ws and cur not in hol:
            remaining -= step
    return float(cur)


# -- Statistical: fringe (continued) --


def SKEWP(*args: Any) -> float | ExcelError:
    """=SKEW.P(...) -> population skewness (biased, divides by n with the
    population standard deviation)."""
    data = _flatten_numeric(args)
    n = len(data)
    if n < 1:
        return ExcelError.DIV0
    m = sum(data) / n
    sp = statistics.pstdev(data)
    if sp == 0:
        return ExcelError.DIV0
    return sum(((v - m) / sp) ** 3 for v in data) / n


def F_TEST(array1: Vec, array2: Vec) -> float | ExcelError:
    """=F.TEST(array1, array2) -> two-tailed probability that the variances
    of the two samples are not significantly different."""
    a = _vec_data(array1)
    b = _vec_data(array2)
    if len(a) < 2 or len(b) < 2:
        return ExcelError.DIV0
    va = statistics.variance(a)
    vb = statistics.variance(b)
    if va == 0 or vb == 0:
        return ExcelError.DIV0
    f = va / vb
    df1 = len(a) - 1
    df2 = len(b) - 1
    rt = 1.0 - _f_cdf(f, df1, df2)
    p = 2.0 * min(rt, 1.0 - rt)
    return p


# -- Financial: bonds and Treasury securities --
#
# Day-count basis codes match the rest of the library: 0 = US (NASD)
# 30/360, 1 = actual/actual, 2 = actual/360, 3 = actual/365, 4 =
# European 30/360. Coupon-period math (COUP* family, PRICE, YIELD,
# DURATION) is driven by a coupon schedule generated backwards from the
# maturity date with end-of-month awareness. Formulas follow Microsoft's
# documented definitions; verified against their published examples.


def _valid_basis(basis: int) -> bool:
    return 0 <= int(basis) <= 4


def _valid_freq(freq: int) -> bool:
    return int(freq) in (1, 2, 4)


def _date(serial: float) -> _dt.date:
    return _from_serial(float(serial)).date()


def _yf(d1: _dt.date, d2: _dt.date, basis: int) -> float:
    """Year fraction between two dates for a basis (dates, not serials)."""
    res = YEARFRAC(_to_serial(d1), _to_serial(d2), int(basis))
    return float(res) if not isinstance(res, ExcelError) else math.nan


def _daycount(d1: _dt.date, d2: _dt.date, basis: int) -> int:
    """Signed day count between two dates honouring 30/360 bases."""
    b = int(basis)
    if b == 0:
        return DAYS360(_to_serial(d1), _to_serial(d2), method=False)
    if b == 4:
        return DAYS360(_to_serial(d1), _to_serial(d2), method=True)
    return (d2 - d1).days


def _add_months(y: int, m: int, delta: int) -> tuple[int, int]:
    idx = y * 12 + (m - 1) + delta
    return idx // 12, idx % 12 + 1


def _coupon_date(maturity: _dt.date, k: int, months: int, eom: bool) -> _dt.date:
    """The coupon date k periods before maturity, end-of-month aware."""
    y, m = _add_months(maturity.year, maturity.month, -k * months)
    day = _last_day(y, m) if eom else min(maturity.day, _last_day(y, m))
    return _dt.date(y, m, day)


def _coupon_info(sd: _dt.date, md: _dt.date, freq: int) -> tuple[_dt.date, _dt.date, int]:
    """(previous coupon date, next coupon date, number of coupons) for a
    settlement date, generating the schedule backwards from maturity."""
    months = 12 // int(freq)
    eom = md.day == _last_day(md.year, md.month)
    k = 0
    while True:
        k += 1
        cd = _coupon_date(md, k, months, eom)
        if cd <= sd:
            return cd, _coupon_date(md, k - 1, months, eom), k


def _coup_days(pcd: _dt.date, ncd: _dt.date, freq: int, basis: int) -> float:
    """Days in the coupon period containing settlement."""
    b = int(basis)
    if b == 1:
        return float((ncd - pcd).days)
    if b == 3:
        return 365.0 / freq
    return 360.0 / freq  # bases 0, 2, 4


def COUPPCD(
    settlement: float, maturity: float, frequency: int, basis: int = 0
) -> float | ExcelError:
    """=COUPPCD(settlement, maturity, frequency, [basis]) -> serial of the
    coupon date on or before settlement."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    pcd, _, _ = _coupon_info(sd, md, int(frequency))
    return _to_serial(pcd)


def COUPNCD(
    settlement: float, maturity: float, frequency: int, basis: int = 0
) -> float | ExcelError:
    """=COUPNCD(settlement, maturity, frequency, [basis]) -> serial of the
    next coupon date after settlement."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    _, ncd, _ = _coupon_info(sd, md, int(frequency))
    return _to_serial(ncd)


def COUPNUM(settlement: float, maturity: float, frequency: int, basis: int = 0) -> int | ExcelError:
    """=COUPNUM(...) -> number of coupons payable between settlement and maturity."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    return _coupon_info(sd, md, int(frequency))[2]


def COUPDAYBS(
    settlement: float, maturity: float, frequency: int, basis: int = 0
) -> float | ExcelError:
    """=COUPDAYBS(...) -> days from the beginning of the coupon period to settlement."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    pcd, _, _ = _coupon_info(sd, md, int(frequency))
    return float(_daycount(pcd, sd, int(basis)))


def COUPDAYSNC(
    settlement: float, maturity: float, frequency: int, basis: int = 0
) -> float | ExcelError:
    """=COUPDAYSNC(...) -> days from settlement to the next coupon date."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    _, ncd, _ = _coupon_info(sd, md, int(frequency))
    return float(_daycount(sd, ncd, int(basis)))


def COUPDAYS(
    settlement: float, maturity: float, frequency: int, basis: int = 0
) -> float | ExcelError:
    """=COUPDAYS(...) -> days in the coupon period that contains settlement."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    if int(basis) == 1:
        md = _coupdays_anchor(sd, md, 12 // int(frequency))
    pcd, ncd, _ = _coupon_info(sd, md, int(frequency))
    return _coup_days(pcd, ncd, int(frequency), int(basis))


def _coupdays_anchor(sd: _dt.date, md: _dt.date, months: int) -> _dt.date:
    """The maturity Excel's actual/actual COUPDAYS measures from: maturity
    stepped back one period at a time, the day clamped to each month and no
    end-of-month rule, while it stays after settlement. So COUPDAYS(DATE(2024,
    4,1),DATE(2026,8,31),2,1) is 182, not the 184 days from COUPPCD to COUPNCD.
    The rule is IronCalc's (`coupdays_actual`, issue 1682); PRICE and the rest
    use the coupon period itself."""
    while True:
        y, m = _add_months(md.year, md.month, -months)
        earlier = _dt.date(y, m, min(md.day, _last_day(y, m)))
        if earlier <= sd:
            return md
        md = earlier


def _price(
    sd: _dt.date, md: _dt.date, rate: float, yld: float, redemption: float, freq: int, basis: int
) -> float:
    pcd, ncd, n = _coupon_info(sd, md, freq)
    e = _coup_days(pcd, ncd, freq, basis)
    a = float(_daycount(pcd, sd, basis))
    dsc = e - a  # Excel's PRICE uses E - A, not the actual days, for bases 2 and 3
    coupon = 100.0 * rate / freq
    if n > 1:
        dsc_e = dsc / e
        total = redemption / (1 + yld / freq) ** (n - 1 + dsc_e)
        total -= coupon * a / e
        for k in range(1, n + 1):
            total += coupon / (1 + yld / freq) ** (k - 1 + dsc_e)
        return float(total)
    # Single remaining coupon: simple interest for the final stub period.
    return float((redemption + coupon) / (1 + (yld / freq) * (dsc / e)) - coupon * a / e)


def _quasi_dates(anchor: _dt.date, months: int, step: int, until: Any) -> list[_dt.date]:
    """Coupon dates from ``anchor`` in steps of ``months`` (``step`` -1 goes
    back), up to the first date for which ``until(date)`` holds."""
    eom = anchor.day == _last_day(anchor.year, anchor.month)
    out = [anchor]
    k = 0
    while not until(out[-1]):
        k += 1
        out.append(_coupon_date(anchor, -step * k, months, eom))
    return out


def ODDFPRICE(
    settlement: float,
    maturity: float,
    issue: float,
    first_coupon: float,
    rate: float,
    yld: float,
    redemption: float,
    frequency: int,
    basis: int = 0,
) -> float | ExcelError:
    """=ODDFPRICE(...) -> price per $100 of a security with an odd first period.

    Microsoft's long-period formula; a short first period is its case with one
    quasi-coupon period.
    """
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    r, y, red = float(rate), float(yld), float(redemption)
    if r < 0 or y < 0 or red <= 0:
        return ExcelError.NUM
    sd, md, iss, fc = _date(settlement), _date(maturity), _date(issue), _date(first_coupon)
    if not iss < sd < fc < md:
        return ExcelError.NUM
    return _oddf_price(sd, md, iss, fc, r, y, red, int(frequency), int(basis))


def _oddf_price(
    sd: _dt.date,
    md: _dt.date,
    iss: _dt.date,
    fc: _dt.date,
    r: float,
    y: float,
    red: float,
    f: int,
    b: int,
) -> float:
    """ODDFPRICE on validated arguments."""
    months = 12 // f
    # Quasi-coupon dates back from the first coupon, past the issue date.
    back = _quasi_dates(fc, months, -1, lambda d: d <= iss)
    dc = a = 0.0
    for hi, lo in zip(back, back[1:], strict=False):
        nl = _coup_days(lo, hi, f, b)
        # A whole quasi-period counts as 1 even when its actual days differ from NL.
        dc += 1.0 if lo >= iss else _daycount(iss, hi, b) / nl
        if sd > lo:
            a += _daycount(max(lo, iss), min(hi, sd), b) / nl
    # The quasi-coupon period holding settlement, and whole periods after it.
    nxt = next(i for i in range(len(back) - 1, -1, -1) if back[i] > sd)
    ncd, pcd = back[nxt], back[nxt + 1]
    e = _coup_days(pcd, ncd, f, b)
    dsc = _daycount(sd, ncd, b) / e
    nq = nxt  # quasi periods from ncd to the first coupon
    n = len(_quasi_dates(fc, months, 1, lambda d: d >= md)) - 1  # coupons after the first
    coupon = 100.0 * r / f
    v = 1 + y / f
    total = red / v ** (n + nq + dsc) + coupon * dc / v ** (nq + dsc)
    total += sum(coupon / v ** (k + nq + dsc) for k in range(1, n + 1))
    return float(total - coupon * a)


def _oddl_args(
    settlement: float,
    maturity: float,
    last_interest: float,
    rate: float,
    x: float,
    redemption: float,
    frequency: int,
    basis: int,
) -> tuple[float, float, float] | ExcelError:
    """(DC, DSC, A) in quasi-coupon units for ODDLPRICE/ODDLYIELD; ``x`` is
    the yield or price, which must be >= 0."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    if float(rate) < 0 or float(x) < 0 or float(redemption) <= 0:
        return ExcelError.NUM
    sd, md, li = _date(settlement), _date(maturity), _date(last_interest)
    if not li < sd < md:
        return ExcelError.NUM
    f, b = int(frequency), int(basis)
    months = 12 // f
    # Quasi-coupon periods from the last interest date, counted on maturity's
    # own schedule, so the last one can run past a whole period: from 2024-02-29
    # to a 2024-08-30 maturity is one period, not two. Each NL is measured, and
    # basis 0 measures NL and DC with both dates moved off a month end. The
    # scheme is ExcelFinancialFunctions' `oddLFunc`, as IronCalc ports it.
    ncd = _coupon_info(li, md, f)[1]
    nc = ((md.year - ncd.year) * 12 + md.month - ncd.month) // months + 1

    def days(d1: _dt.date, d2: _dt.date) -> float:
        return max(0.0, float(_daycount(d1, d2, b)))

    def period(d1: _dt.date, d2: _dt.date) -> float:
        return max(0.0, _days360_both(d1, d2)) if b == 0 else days(d1, d2)

    dc = dsc = a = 0.0
    early = li
    for k in range(1, nc + 1):
        y, m = _add_months(early.year, early.month, months)
        late = _dt.date(y, m, min(early.day, _last_day(y, m)))
        nl = period(early, late)
        dci = nl if k < nc else period(early, md)
        dc += dci / nl
        a += (dci if late < sd else days(early, sd) if early < sd else 0.0) / nl
        dsc += days(max(sd, early), min(md, late)) / nl
        early = late
    return dc, dsc, a


def _days360_both(d1: _dt.date, d2: _dt.date) -> float:
    """US 30/360 days with both dates moved off a month end, February's too."""
    day1, day2 = d1.day, d2.day
    if d2.month == 2 and day2 == _last_day(d2.year, 2) or day2 == 31:
        day2 = 30
    if day1 == 31 or (d1.month == 2 and day1 == _last_day(d1.year, 2)):
        day1 = 30
    return float(360 * (d2.year - d1.year) + 30 * (d2.month - d1.month) + day2 - day1)


def ODDLPRICE(
    settlement: float,
    maturity: float,
    last_interest: float,
    rate: float,
    yld: float,
    redemption: float,
    frequency: int,
    basis: int = 0,
) -> float | ExcelError:
    """=ODDLPRICE(...) -> price per $100 of a security with an odd last period."""
    t = _oddl_args(settlement, maturity, last_interest, rate, yld, redemption, frequency, basis)
    if isinstance(t, ExcelError):
        return t
    dc, dsc, a = t
    f, coupon = int(frequency), 100.0 * float(rate) / int(frequency)
    return (float(redemption) + dc * coupon) / (1 + dsc * float(yld) / f) - a * coupon


def ODDLYIELD(
    settlement: float,
    maturity: float,
    last_interest: float,
    rate: float,
    pr: float,
    redemption: float,
    frequency: int,
    basis: int = 0,
) -> float | ExcelError:
    """=ODDLYIELD(...) -> yield of a security with an odd last period (closed form)."""
    if float(pr) <= 0:
        return ExcelError.NUM
    t = _oddl_args(settlement, maturity, last_interest, rate, pr, redemption, frequency, basis)
    if isinstance(t, ExcelError):
        return t
    dc, dsc, a = t
    f, coupon = int(frequency), 100.0 * float(rate) / int(frequency)
    dirty = a * coupon + float(pr)
    return (dc * coupon + float(redemption) - dirty) / dirty * f / dsc


def ODDFYIELD(
    settlement: float,
    maturity: float,
    issue: float,
    first_coupon: float,
    rate: float,
    pr: float,
    redemption: float,
    frequency: int,
    basis: int = 0,
) -> float | ExcelError:
    """=ODDFYIELD(...) -> yield of a security with an odd first period, solved from ODDFPRICE."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    r, p, red = float(rate), float(pr), float(redemption)
    if r < 0 or p <= 0 or red <= 0:
        return ExcelError.NUM
    sd, md, iss, fc = _date(settlement), _date(maturity), _date(issue), _date(first_coupon)
    if not iss < sd < fc < md:
        return ExcelError.NUM
    f, b = int(frequency), int(basis)

    def g(y: float) -> float:
        return _oddf_price(sd, md, iss, fc, r, y, red, f, b) - p

    return _solve_monotone(g, -0.9999 * f, 1.0)


def PRICE(
    settlement: float,
    maturity: float,
    rate: float,
    yld: float,
    redemption: float,
    frequency: int,
    basis: int = 0,
) -> float | ExcelError:
    """=PRICE(settlement, maturity, rate, yld, redemption, frequency, [basis])
    -> price per $100 face of a periodic-coupon security."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    if float(rate) < 0 or float(yld) < 0 or float(redemption) <= 0:
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    return _price(sd, md, float(rate), float(yld), float(redemption), int(frequency), int(basis))


def YIELD(
    settlement: float,
    maturity: float,
    rate: float,
    pr: float,
    redemption: float,
    frequency: int,
    basis: int = 0,
) -> float | ExcelError:
    """=YIELD(settlement, maturity, rate, pr, redemption, frequency, [basis])
    -> yield of a periodic-coupon security, solved from PRICE."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    if float(rate) < 0 or float(pr) <= 0 or float(redemption) <= 0:
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    f = int(frequency)
    b = int(basis)
    target = float(pr)

    def g(y: float) -> float:
        return _price(sd, md, float(rate), y, float(redemption), f, b) - target

    return _solve_monotone(g, -0.9999, 1.0)


def DURATION(
    settlement: float, maturity: float, coupon: float, yld: float, frequency: int, basis: int = 0
) -> float | ExcelError:
    """=DURATION(...) -> Macaulay duration in years of a periodic-coupon security."""
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    if float(coupon) < 0 or float(yld) < 0:
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    f = int(frequency)
    pcd, ncd, n = _coupon_info(sd, md, f)
    e = _coup_days(pcd, ncd, f, int(basis))
    dsc = e - float(_daycount(pcd, sd, int(basis)))  # E - A, as in PRICE
    ndiff = dsc / e - 1.0  # fractional-period offset, coupon-consistent
    cpn = float(coupon) * 100.0 / f
    y = float(yld) / f + 1.0
    num = 0.0
    den = 0.0
    for t in range(1, n):
        disc = y ** (t + ndiff)
        num += (t + ndiff) * cpn / disc
        den += cpn / disc
    disc = y ** (n + ndiff)
    num += (n + ndiff) * (cpn + 100.0) / disc
    den += (cpn + 100.0) / disc
    return float((num / den) / f)


def MDURATION(
    settlement: float, maturity: float, coupon: float, yld: float, frequency: int, basis: int = 0
) -> float | ExcelError:
    """=MDURATION(...) -> modified duration = DURATION / (1 + yld/frequency)."""
    dur = DURATION(settlement, maturity, coupon, yld, frequency, basis)
    if isinstance(dur, ExcelError):
        return dur
    return dur / (1 + float(yld) / int(frequency))


def DISC(
    settlement: float, maturity: float, pr: float, redemption: float, basis: int = 0
) -> float | ExcelError:
    """=DISC(...) -> discount rate of a security."""
    if not _valid_basis(basis):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    yf = _yf(sd, md, int(basis))
    if math.isnan(yf) or yf == 0 or float(redemption) == 0:
        return ExcelError.NUM
    return (float(redemption) - float(pr)) / float(redemption) / yf


def PRICEDISC(
    settlement: float, maturity: float, discount: float, redemption: float, basis: int = 0
) -> float | ExcelError:
    """=PRICEDISC(...) -> price per $100 of a discounted security."""
    if not _valid_basis(basis):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    yf = _yf(sd, md, int(basis))
    return float(redemption) - float(discount) * float(redemption) * yf


def YIELDDISC(
    settlement: float, maturity: float, pr: float, redemption: float, basis: int = 0
) -> float | ExcelError:
    """=YIELDDISC(...) -> annual yield of a discounted security."""
    if not _valid_basis(basis):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    yf = _yf(sd, md, int(basis))
    if math.isnan(yf) or yf == 0 or float(pr) == 0:
        return ExcelError.NUM
    return (float(redemption) - float(pr)) / float(pr) / yf


def RECEIVED(
    settlement: float, maturity: float, investment: float, discount: float, basis: int = 0
) -> float | ExcelError:
    """=RECEIVED(...) -> amount received at maturity for a fully invested security."""
    if not _valid_basis(basis):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    yf = _yf(sd, md, int(basis))
    denom = 1 - float(discount) * yf
    if denom == 0:
        return ExcelError.NUM
    return float(investment) / denom


def INTRATE(
    settlement: float, maturity: float, investment: float, redemption: float, basis: int = 0
) -> float | ExcelError:
    """=INTRATE(...) -> interest rate for a fully invested security."""
    if not _valid_basis(basis):
        return ExcelError.NUM
    sd, md = _date(settlement), _date(maturity)
    if sd >= md:
        return ExcelError.NUM
    yf = _yf(sd, md, int(basis))
    if math.isnan(yf) or yf == 0 or float(investment) == 0:
        return ExcelError.NUM
    return (float(redemption) - float(investment)) / float(investment) / yf


def ACCRINTM(
    issue: float, settlement: float, rate: float, par: float = 1000.0, basis: int = 0
) -> float | ExcelError:
    """=ACCRINTM(issue, settlement, rate, [par], [basis]) -> accrued interest
    for a security that pays interest at maturity."""
    if not _valid_basis(basis) or float(rate) <= 0 or float(par) <= 0:
        return ExcelError.NUM
    iss, sd = _date(issue), _date(settlement)
    if iss >= sd:
        return ExcelError.NUM
    return float(par) * float(rate) * _yf(iss, sd, int(basis))


# -- ACCRINT --
#
# Ported from IronCalc's `base/src/functions/financial/accrint.rs`
# (Apache-2.0), itself a port of the ExcelFinancialFunctions library
# (bonds.fs, daycountbasis.fs). IronCalc's own test workbooks hold Excel's
# answers for it; see THIRD-PARTY-NOTICES.md.


def _acc_last_day(d: _dt.date) -> bool:
    return d.day == _last_day(d.year, d.month)


def _acc_change_month(d: _dt.date, n: int, last_day: bool) -> _dt.date:
    """``d`` moved ``n`` months, the day clamped to the month (.NET
    AddMonths); then the month's last day when ``last_day``."""
    y, m = _add_months(d.year, d.month, n)
    return _dt.date(y, m, _last_day(y, m) if last_day else min(d.day, _last_day(y, m)))


def _acc_360(start: _dt.date, end: _dt.date, modify_both: bool) -> float:
    """US (NASD) 30/360, with ExcelFinancialFunctions' `ModifyBothDates` option."""
    sd, ed = start.day, end.day
    end_feb = end.month == 2 and _acc_last_day(end)
    start_feb = start.month == 2 and _acc_last_day(start)
    if end_feb and (start_feb or modify_both):
        ed = 30
    if ed == 31 and (sd >= 30 or modify_both):
        ed = 30
    if sd == 31 or start_feb:
        sd = 30
    return float((end.year - start.year) * 360 + (end.month - start.month) * 30 + (ed - sd))


def _acc_360_eu(start: _dt.date, end: _dt.date) -> float:
    sd, ed = min(start.day, 30), min(end.day, 30)
    return float((end.year - start.year) * 360 + (end.month - start.month) * 30 + (ed - sd))


def _acc_365(start: _dt.date, end: _dt.date) -> float:
    """Excel's Actual/365 denominator: February past the 28th counts as the 28th."""
    s = start.replace(day=28) if start.month == 2 and start.day > 28 else start
    e = end.replace(day=28) if end.month == 2 and end.day > 28 else end
    return float((end.year - start.year) * 365 + (e - s).days)


def _acc_days(start: _dt.date, end: _dt.date, numerator: bool, basis: int) -> float:
    if basis == 0:
        return _acc_360(start, end, False)
    if basis == 4:
        return _acc_360_eu(start, end)
    if basis == 2 and not numerator:
        return _acc_360(start, end, False)
    if basis == 3 and not numerator:
        return _acc_365(start, end)
    return float((end - start).days)


def _acc_find_pcd_ncd(
    start: _dt.date, end: _dt.date, months: int, last_day: bool
) -> tuple[_dt.date, _dt.date]:
    """Step from ``start`` by ``months`` until ``end`` is reached: (front, trailing)."""
    front, trailing = start, end
    while not (front >= end if months > 0 else front <= end):
        trailing = front
        front = _acc_change_month(front, months, last_day)
    return front, trailing


def _acc_coup_days(settl: _dt.date, mat: _dt.date, freq: int, basis: int) -> float:
    if basis in (0, 2, 4):
        return 360.0 / freq
    if basis == 3:
        return 365.0 / freq
    pcd, ncd = _acc_find_pcd_ncd(mat, settl, -(12 // freq), _acc_last_day(mat))
    return float((ncd - pcd).days)


def ACCRINT(
    issue: float,
    first_interest: float,
    settlement: float,
    rate: float,
    par: float = 1000.0,
    frequency: int = 1,
    basis: int = 0,
    calc_method: bool = True,
) -> float | ExcelError:
    """=ACCRINT(issue, first_interest, settlement, rate, [par], [frequency],
    [basis], [calc_method]) -> accrued interest for a periodic-coupon security:
    par * rate / frequency, times the accrued share of each quasi-coupon
    period, as Excel computes it. ``calc_method`` FALSE counts no full period
    before the one holding settlement.
    """
    if not _valid_basis(basis) or not _valid_freq(frequency):
        return ExcelError.NUM
    r, p = float(rate), float(par)
    if r <= 0 or p <= 0:
        return ExcelError.NUM
    iss, fi, sd = _date(issue), _date(first_interest), _date(settlement)
    if iss >= sd:
        return ExcelError.NUM
    f, b = int(frequency), int(basis)
    months = 12 // f
    eom = _acc_last_day(fi)
    calc = 1.0 if calc_method else 0.0
    reg_pcd = _acc_change_month(fi, -months, eom)
    pcd = _acc_find_pcd_ncd(fi, sd, months, eom)[1] if sd > fi and calc_method else reg_pcd
    acc = _acc_days(max(iss, pcd), sd, True, b) / _acc_coup_days(reg_pcd, fi, f, b)
    front = pcd
    while front > iss:
        period_end = front
        front = _acc_change_month(front, -months, eom)
        if iss <= front:
            acc += calc  # a whole period inside the accrual span
            continue
        num = _acc_360(iss, period_end, False) if b == 0 else _acc_days(iss, period_end, True, b)
        if b == 0:
            den = _acc_360(front, period_end, True)
        elif b == 3:
            den = 365.0 / f
        else:
            den = _acc_days(front, period_end, False, b)
        acc += num / den
    return p * r / f * acc


def PRICEMAT(
    settlement: float, maturity: float, issue: float, rate: float, yld: float, basis: int = 0
) -> float | ExcelError:
    """=PRICEMAT(...) -> price per $100 of a security paying interest at maturity."""
    if not _valid_basis(basis):
        return ExcelError.NUM
    sd, md, iss = _date(settlement), _date(maturity), _date(issue)
    if sd >= md:
        return ExcelError.NUM
    dsm = _yf(sd, md, int(basis))
    dim = _yf(iss, md, int(basis))
    dis = _yf(iss, sd, int(basis))
    denom = 1 + dsm * float(yld)
    if denom == 0:
        return ExcelError.NUM
    return (100 + dim * float(rate) * 100) / denom - dis * float(rate) * 100


def YIELDMAT(
    settlement: float, maturity: float, issue: float, rate: float, pr: float, basis: int = 0
) -> float | ExcelError:
    """=YIELDMAT(...) -> annual yield of a security paying interest at maturity."""
    if not _valid_basis(basis):
        return ExcelError.NUM
    sd, md, iss = _date(settlement), _date(maturity), _date(issue)
    if sd >= md:
        return ExcelError.NUM
    dsm = _yf(sd, md, int(basis))
    dim = _yf(iss, md, int(basis))
    dis = _yf(iss, sd, int(basis))
    base = float(pr) / 100 + dis * float(rate)
    if base == 0 or dsm == 0:
        return ExcelError.NUM
    return ((1 + dim * float(rate)) - base) / base / dsm


def _tbill_dsm(settlement: float, maturity: float, x: float) -> int | ExcelError:
    """Days settlement->maturity; maturity at most one calendar year later."""
    if any(isinstance(a, bool) for a in (settlement, maturity, x)):
        return ExcelError.VALUE  # Excel rejects logicals here
    sd, md = _date(settlement), _date(maturity)
    dsm = (md - sd).days
    year_on = EDATE(settlement, 12)
    if dsm <= 0 or isinstance(year_on, ExcelError) or float(maturity) > year_on:
        return ExcelError.NUM
    return dsm


def TBILLPRICE(settlement: float, maturity: float, discount: float) -> float | ExcelError:
    """=TBILLPRICE(settlement, maturity, discount) -> price per $100 of a T-bill."""
    dsm = _tbill_dsm(settlement, maturity, discount)
    if isinstance(dsm, ExcelError):
        return dsm
    if float(discount) <= 0:
        return ExcelError.NUM
    res = 100 * (1 - float(discount) * dsm / 360)
    return res if res >= 0 else ExcelError.NUM


def TBILLYIELD(settlement: float, maturity: float, pr: float) -> float | ExcelError:
    """=TBILLYIELD(settlement, maturity, pr) -> yield of a T-bill."""
    dsm = _tbill_dsm(settlement, maturity, pr)
    if isinstance(dsm, ExcelError):
        return dsm
    if float(pr) <= 0:
        return ExcelError.NUM
    return (100 - float(pr)) / float(pr) * (360 / dsm)


def TBILLEQ(settlement: float, maturity: float, discount: float) -> float | ExcelError:
    """=TBILLEQ(settlement, maturity, discount) -> bond-equivalent yield of a T-bill.

    Past 182 days, solves (1 - dsm*d/360) * (1 + y/2) * (1 + extra*y/year) = 1
    for y, where extra = dsm - year/2 (IronCalc's form of Excel's rule).
    """
    dsm = _tbill_dsm(settlement, maturity, discount)
    if isinstance(dsm, ExcelError):
        return dsm
    d = float(discount)
    if d <= 0:
        return ExcelError.NUM
    if dsm < 183:
        denom = 360 - d * dsm
        if denom == 0:
            return ExcelError.NUM
        return 365 * d / denom
    year = 366.0 if dsm == 366 else 365.0
    extra = dsm - year / 2
    alpha = 1 - dsm * d / 360
    beta = 0.5 + extra / year
    a, b, c = extra * alpha / (2 * year), alpha * beta, alpha - 1
    disc = b * b - 4 * a * c
    if a == 0 or disc < 0:
        return ExcelError.NUM
    return (-b + math.sqrt(disc)) / (2 * a)


def _dollar_digits(fraction: int) -> int:
    """ceil(log10(fraction)), exactly: 16 -> 2, 10 -> 1, 1 -> 0."""
    return len(str(fraction - 1)) if fraction > 1 else 0


def DOLLARDE(fractional_dollar: float, fraction: int) -> float | ExcelError:
    """=DOLLARDE(fractional_dollar, fraction) -> fractional dollar price
    (integer.numerator) converted to a decimal number."""
    frac = int(fraction)
    if frac < 0:
        return ExcelError.NUM
    if frac == 0:
        return ExcelError.DIV0
    val = float(fractional_dollar)
    sign = -1.0 if val < 0 else 1.0
    val = abs(val)
    ipart = math.floor(val)
    fpart = val - ipart
    n = _dollar_digits(frac)
    return float(sign * (ipart + fpart * (10**n) / frac))


def DOLLARFR(decimal_dollar: float, fraction: int) -> float | ExcelError:
    """=DOLLARFR(decimal_dollar, fraction) -> decimal dollar price converted
    to fractional notation (integer.numerator)."""
    frac = int(fraction)
    if frac < 0:
        return ExcelError.NUM
    if frac == 0:
        return ExcelError.DIV0
    val = float(decimal_dollar)
    sign = -1.0 if val < 0 else 1.0
    val = abs(val)
    ipart = math.floor(val)
    fpart = val - ipart
    n = _dollar_digits(frac)
    return float(sign * (ipart + fpart * frac / (10**n)))


def RRI(nper: float, pv: float, fv: float) -> float | ExcelError:
    """=RRI(nper, pv, fv) -> equivalent per-period interest rate for growth."""
    if float(nper) <= 0 or float(pv) == 0:
        return ExcelError.NUM
    return float((float(fv) / float(pv)) ** (1 / float(nper)) - 1)


def PDURATION(rate: float, pv: float, fv: float) -> float | ExcelError:
    """=PDURATION(rate, pv, fv) -> periods required to reach fv from pv."""
    r = float(rate)
    if r <= 0 or float(pv) <= 0 or float(fv) <= 0:
        return ExcelError.NUM
    return (math.log(float(fv)) - math.log(float(pv))) / math.log(1 + r)


def ISPMT(rate: float, per: float, nper: float, pv: float) -> float | ExcelError:
    """=ISPMT(rate, per, nper, pv) -> interest paid during a period under
    straight-line (non-amortising) principal repayment."""
    if float(nper) == 0:
        return ExcelError.DIV0
    return -float(pv) * float(rate) * (float(nper) - float(per)) / float(nper)


def _solve_monotone(f: Callable[[float], float], lo: float, hi: float) -> float | ExcelError:
    """Bisection root-finder for a monotone f, expanding hi to bracket a sign
    change. Used to invert PRICE for YIELD."""
    flo = f(lo)
    fhi = f(hi)
    it = 0
    while flo * fhi > 0 and it < 100:
        hi *= 2
        fhi = f(hi)
        it += 1
    if flo * fhi > 0:
        return ExcelError.NUM
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = f(mid)
        if abs(fm) < 1e-10:
            return mid
        if flo * fm < 0:
            hi = mid
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


# -- Engineering: unit conversion (CONVERT) --
#
# Each non-temperature unit maps to (category, factor) where factor is the
# number of that category's base unit per one of this unit. Conversion is
# number * from_factor / to_factor, only within a category. Units in
# `_CONVERT_METRIC` additionally accept SI prefixes (and bit/byte accept
# binary prefixes); a prefix is tried only when the whole abbreviation is
# not itself a unit, so standalone units (e.g. "min", "mi") win. Temperature
# is handled separately because its conversions carry offsets. This covers
# the common Excel unit table; the most exotic cubic/area variants and
# prefixes on temperature units are not modelled.

_CONVERT_UNITS: dict[str, tuple[str, float]] = {
    # Mass (base: gram)
    "g": ("mass", 1.0),
    "sg": ("mass", 14593.90294),
    "lbm": ("mass", 453.59237),
    "u": ("mass", 1.66053906660e-24),
    "ozm": ("mass", 28.349523125),
    "grain": ("mass", 0.06479891),
    "cwt": ("mass", 45359.237),
    "shweight": ("mass", 45359.237),
    "uk_cwt": ("mass", 50802.34544),
    "lcwt": ("mass", 50802.34544),
    "hweight": ("mass", 50802.34544),
    "stone": ("mass", 6350.29318),
    "ton": ("mass", 907184.74),
    "uk_ton": ("mass", 1016046.9088),
    "LTON": ("mass", 1016046.9088),
    "brton": ("mass", 1016046.9088),
    # Distance (base: meter)
    "m": ("dist", 1.0),
    "mi": ("dist", 1609.344),
    "Nmi": ("dist", 1852.0),
    "in": ("dist", 0.0254),
    "ft": ("dist", 0.3048),
    "yd": ("dist", 0.9144),
    "ang": ("dist", 1e-10),
    "ell": ("dist", 1.143),
    "ly": ("dist", 9.4607304725808e15),
    "parsec": ("dist", 3.0856775814671916e16),
    "pc": ("dist", 3.0856775814671916e16),
    "Pica": ("dist", 0.0254 / 72),
    "Picapt": ("dist", 0.0254 / 72),
    "pica": ("dist", 0.0254 / 6),
    "survey_mi": ("dist", 1609.3472186944),
    # Time (base: second)
    "sec": ("time", 1.0),
    "s": ("time", 1.0),
    "mn": ("time", 60.0),
    "min": ("time", 60.0),
    "hr": ("time", 3600.0),
    "day": ("time", 86400.0),
    "d": ("time", 86400.0),
    "yr": ("time", 31557600.0),
    # Pressure (base: pascal)
    "Pa": ("pres", 1.0),
    "p": ("pres", 1.0),
    "atm": ("pres", 101325.0),
    "at": ("pres", 101325.0),
    "mmHg": ("pres", 133.322),  # Excel's factor, not the 133.322387415 definition
    "psi": ("pres", 6894.757293168),
    "Torr": ("pres", 101325.0 / 760.0),
    # Force (base: newton)
    "N": ("force", 1.0),
    "dyn": ("force", 1e-5),
    "dy": ("force", 1e-5),
    "lbf": ("force", 4.4482216152605),
    "pond": ("force", 9.80665e-3),
    # Energy (base: joule)
    "J": ("energy", 1.0),
    "e": ("energy", 1e-7),
    "c": ("energy", 4.184),
    "cal": ("energy", 4.1868),
    "eV": ("energy", 1.602176634e-19),
    "ev": ("energy", 1.602176634e-19),
    "HPh": ("energy", 2684519.537696172792),
    "hh": ("energy", 2684519.537696172792),
    "Wh": ("energy", 3600.0),
    "wh": ("energy", 3600.0),
    "flb": ("energy", 1.3558179483314004),
    "BTU": ("energy", 1055.05585262),
    "btu": ("energy", 1055.05585262),
    # Power (base: watt)
    "W": ("power", 1.0),
    "w": ("power", 1.0),
    "HP": ("power", 745.69987158227022),
    "h": ("power", 745.69987158227022),
    "PS": ("power", 735.49875),
    # Magnetism (base: tesla)
    "T": ("mag", 1.0),
    "ga": ("mag", 1e-4),
    # Volume (base: liter)
    "l": ("vol", 1.0),
    "L": ("vol", 1.0),
    "lt": ("vol", 1.0),
    "tsp": ("vol", 0.00492892159375),
    "tspm": ("vol", 0.005),
    "tbs": ("vol", 0.01478676478125),
    "oz": ("vol", 0.0295735295625),
    "cup": ("vol", 0.2365882365),
    "pt": ("vol", 0.473176473),
    "us_pt": ("vol", 0.473176473),
    "uk_pt": ("vol", 0.56826125),
    "qt": ("vol", 0.946352946),
    "uk_qt": ("vol", 1.1365225),
    "gal": ("vol", 3.785411784),
    "uk_gal": ("vol", 4.54609),
    "m3": ("vol", 1000.0),
    "ft3": ("vol", 28.316846592),
    "in3": ("vol", 0.016387064),
    "yd3": ("vol", 764.554857984),
    "barrel": ("vol", 158.987294928),
    "bushel": ("vol", 35.23907016688),
    "GRT": ("vol", 2831.6846592),
    "regton": ("vol", 2831.6846592),
    "MTON": ("vol", 1132.67386368),
    # Area (base: square meter)
    "m2": ("area", 1.0),
    "mi2": ("area", 2589988.110336),
    "Nmi2": ("area", 3429904.0),
    "in2": ("area", 0.00064516),
    "ft2": ("area", 0.09290304),
    "yd2": ("area", 0.83612736),
    "ang2": ("area", 1e-20),
    "ar": ("area", 100.0),
    "ha": ("area", 10000.0),
    "Morgen": ("area", 2500.0),
    "us_acre": ("area", 4046.87260987),
    "uk_acre": ("area", 4046.8564224),
    # Speed (base: meter/second)
    "m/s": ("speed", 1.0),
    "m/sec": ("speed", 1.0),
    "km/h": ("speed", 1000.0 / 3600.0),
    "kmh": ("speed", 1000.0 / 3600.0),
    "mph": ("speed", 0.44704),
    "kn": ("speed", 1852.0 / 3600.0),
    "admkn": ("speed", 0.5147733333333333),
    "m/h": ("speed", 1.0 / 3600.0),
    "m/hr": ("speed", 1.0 / 3600.0),
    # Information (base: bit)
    "bit": ("info", 1.0),
    "byte": ("info", 8.0),
}

# Square and cubic forms of length units: "ft2" and "ft^2" are both accepted.
for _u in ("ang", "ft", "in", "ly", "m", "mi", "Nmi", "Pica", "Picapt", "yd"):
    _f = _CONVERT_UNITS[_u][1]
    for _sep in ("", "^"):
        _CONVERT_UNITS.setdefault(f"{_u}{_sep}2", ("area", _f**2))
        _CONVERT_UNITS.setdefault(f"{_u}{_sep}3", ("vol", _f**3 * 1000.0))

# Units that accept SI (metric) prefixes.
_CONVERT_METRIC: set[str] = {
    "g",
    "u",
    "m",
    "ang",
    "parsec",
    "pc",
    "ly",
    "sec",
    "s",
    "Pa",
    "p",
    "atm",
    "at",
    "mmHg",
    "N",
    "dyn",
    "dy",
    "pond",
    "J",
    "e",
    "c",
    "cal",
    "eV",
    "ev",
    "Wh",
    "wh",
    "W",
    "w",
    "T",
    "ga",
    "l",
    "L",
    "lt",
    "m/s",
    "m/sec",
    "m/h",
    "m/hr",
    "mph",
    "uk_pt",
    "ar",
    "ang2",
    "ang^2",
    "m2",
    "m^2",
    "ang3",
    "ang^3",
    "m3",
    "m^3",
    "bit",
    "byte",
}

_SI_PREFIX: dict[str, float] = {
    "Y": 1e24,
    "Z": 1e21,
    "E": 1e18,
    "P": 1e15,
    "T": 1e12,
    "G": 1e9,
    "M": 1e6,
    "k": 1e3,
    "h": 1e2,
    "da": 1e1,
    "e": 1e1,
    "d": 1e-1,
    "c": 1e-2,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
    "a": 1e-18,
    "z": 1e-21,
    "y": 1e-24,
}

_BIN_PREFIX: dict[str, float] = {
    "Yi": 2.0**80,
    "Zi": 2.0**70,
    "Ei": 2.0**60,
    "Pi": 2.0**50,
    "Ti": 2.0**40,
    "Gi": 2.0**30,
    "Mi": 2.0**20,
    "ki": 2.0**10,
}

_TEMP_ALIAS: dict[str, str] = {
    "C": "C",
    "cel": "C",
    "F": "F",
    "fah": "F",
    "K": "K",
    "kel": "K",
    "Rank": "Rank",
    "Reau": "Reau",
}


def _to_kelvin(v: float, unit: str) -> float:
    if unit == "C":
        return v + 273.15
    if unit == "F":
        return (v - 32.0) * 5.0 / 9.0 + 273.15
    if unit == "Rank":
        return v * 5.0 / 9.0
    if unit == "Reau":
        return v * 1.25 + 273.15
    return v  # K


def _from_kelvin(k: float, unit: str) -> float:
    if unit == "C":
        return k - 273.15
    if unit == "F":
        return (k - 273.15) * 9.0 / 5.0 + 32.0
    if unit == "Rank":
        return k * 9.0 / 5.0
    if unit == "Reau":
        return (k - 273.15) * 0.8
    return k  # K


def _convert_unit(u: str) -> tuple[str, float] | None:
    """Resolve a unit abbreviation (with optional prefix) to (category, factor)."""
    if u in _CONVERT_UNITS:
        return _CONVERT_UNITS[u]
    # Binary prefixes (information units only).
    for pre, mult in _BIN_PREFIX.items():
        if u.startswith(pre):
            rest = u[len(pre) :]
            if rest in _CONVERT_UNITS and rest in _CONVERT_METRIC:
                cat, factor = _CONVERT_UNITS[rest]
                return cat, factor * mult
    # SI prefixes; try the two-character "da" before single characters.
    for pre in ("da", *[k for k in _SI_PREFIX if k != "da"]):
        if u.startswith(pre) and len(u) > len(pre):
            rest = u[len(pre) :]
            if rest in _CONVERT_UNITS and rest in _CONVERT_METRIC:
                cat, factor = _CONVERT_UNITS[rest]
                # A prefix on a square or cubic unit is squared or cubed: Mm2 is 1e12 m2.
                power = int(rest[-1]) if rest[-1] in "23" else 1
                return cat, factor * _SI_PREFIX[pre] ** power
    return None


def _temp_unit(u: str) -> tuple[str, float] | None:
    """A temperature unit and its prefix multiplier; only kelvin takes a prefix."""
    if u in _TEMP_ALIAS:
        return _TEMP_ALIAS[u], 1.0
    for pre in ("da", *[k for k in _SI_PREFIX if k != "da"]):
        if u.startswith(pre) and u[len(pre) :] in ("K", "kel"):
            return "K", _SI_PREFIX[pre]
    return None


def CONVERT(number: float, from_unit: str, to_unit: str) -> float | ExcelError:
    """=CONVERT(number, from_unit, to_unit) -> number converted between two
    measurement units of the same category. Returns #N/A for unknown units or
    a category mismatch."""
    num = float(number)
    fu = str(from_unit)
    tu = str(to_unit)
    # Temperature (offset conversions).
    ft, tt = _temp_unit(fu), _temp_unit(tu)
    if ft or tt:
        if not (ft and tt):
            return ExcelError.NA
        return _from_kelvin(_to_kelvin(num * ft[1], ft[0]), tt[0]) / tt[1]
    f = _convert_unit(fu)
    t = _convert_unit(tu)
    if f is None or t is None:
        return ExcelError.NA
    if f[0] != t[0]:
        return ExcelError.NA
    return num * f[1] / t[1]


# -- Excel 365: lexical-scope higher-order functions --
#
# These take a LambdaValue (any Python callable) plus array data and drive
# the closure. LET and LAMBDA themselves live in the evaluator, since their
# arguments are declarations rather than eager values; the functions here
# are ordinary builtins that receive an already-constructed lambda.


def _as_vec(x: Any) -> Vec:
    return x if isinstance(x, Vec) else Vec([x])


def _one_value(v: Any) -> Any:
    """A lambda's result as one element: a 1x1 array is its value, and a
    larger one is #CALC!, since an array holds no arrays."""
    if isinstance(v, Vec):
        return v.data[0] if len(v.data) == 1 else ExcelError.CALC
    return v


def MAP(*args: Any) -> Vec | ExcelError:
    """=MAP(array1, [array2, ...], lambda) -> element-wise application of the
    lambda across one or more equally-shaped arrays, preserving array1's shape."""
    if len(args) < 2:
        return ExcelError.VALUE
    func = args[-1]
    if not callable(func):
        return ExcelError.VALUE
    arrays = [_as_vec(a) for a in args[:-1]]
    n = len(arrays[0].data)
    if any(len(a.data) != n for a in arrays):
        return ExcelError.NA
    out = [_one_value(func(*[a.data[i] for a in arrays])) for i in range(n)]
    return Vec(out, cols=arrays[0].cols)


def REDUCE(initial: Any, array: Any, func: Any) -> Any:
    """=REDUCE(initial_value, array, lambda(acc, value)) -> the accumulator
    after folding the lambda over every element."""
    if not callable(func):
        return ExcelError.VALUE
    acc = initial
    for v in _as_vec(array).data:
        acc = func(acc, v)
        if isinstance(acc, ExcelError):
            return acc
    return acc


def SCAN(initial: Any, array: Any, func: Any) -> Vec | ExcelError:
    """=SCAN(initial_value, array, lambda(acc, value)) -> the running
    accumulator at each step, same shape as the array."""
    if not callable(func):
        return ExcelError.VALUE
    arr = _as_vec(array)
    acc = initial
    out: list[Any] = []
    for v in arr.data:
        acc = _one_value(func(acc, v))
        out.append(acc)
    return Vec(out, cols=arr.cols)


def BYROW(array: Any, func: Any) -> Vec | ExcelError:
    """=BYROW(array, lambda(row)) -> a column vector holding the lambda's
    result for each row (the row is passed as a 1D Vec)."""
    if not callable(func):
        return ExcelError.VALUE
    arr = _as_vec(array)
    rows, _ = arr.shape
    out = [_one_value(func(arr.row(i))) for i in range(1, rows + 1)]
    return Vec(out, cols=1)


def BYCOL(array: Any, func: Any) -> Vec | ExcelError:
    """=BYCOL(array, lambda(col)) -> a row vector holding the lambda's result
    for each column (the column is passed as a 1D Vec)."""
    if not callable(func):
        return ExcelError.VALUE
    arr = _as_vec(array)
    _, cols = arr.shape
    out = [_one_value(func(arr.col(j))) for j in range(1, cols + 1)]
    return Vec(out, cols=len(out))


def MAKEARRAY(rows: int, cols: int, func: Any) -> Vec | ExcelError:
    """=MAKEARRAY(rows, cols, lambda(row, col)) -> a rows x cols array whose
    cells are the lambda evaluated at 1-based (row, col) indices."""
    if not callable(func):
        return ExcelError.VALUE
    r, c = int(rows), int(cols)
    if r < 1 or c < 1:
        return ExcelError.VALUE
    if _array_too_big(r, c):
        return ExcelError.NUM
    out = [_one_value(func(float(i), float(j))) for i in range(1, r + 1) for j in range(1, c + 1)]
    return Vec(out, cols=c)


# -- Functions the 2026-10-24 corpus run found missing --
#
# Each was a #NAME? in Excel-saved test workbooks (`docs/dev/excel-corpus.md`).

# Excel refuses a trigonometric argument at or past 2^27 radians.
_TRIG_LIMIT = 2.0**27


def _trig_arg(x: float) -> float | ExcelError:
    v = float(x)
    return ExcelError.NUM if abs(v) >= _TRIG_LIMIT else v


def COT(x: float) -> float | ExcelError:
    v = _trig_arg(x)
    if isinstance(v, ExcelError):
        return v
    t = math.tan(v)
    return ExcelError.DIV0 if v == 0 else 1.0 / t


def CSC(x: float) -> float | ExcelError:
    v = _trig_arg(x)
    if isinstance(v, ExcelError):
        return v
    return ExcelError.DIV0 if v == 0 else 1.0 / math.sin(v)


def SEC(x: float) -> float | ExcelError:
    v = _trig_arg(x)
    return v if isinstance(v, ExcelError) else 1.0 / math.cos(v)


def COTH(x: float) -> float | ExcelError:
    v = float(x)  # no argument limit: the hyperbolic functions saturate
    return ExcelError.DIV0 if v == 0 else 1.0 / math.tanh(v)


def CSCH(x: float) -> float | ExcelError:
    v = float(x)
    if v == 0:
        return ExcelError.DIV0
    return 0.0 if abs(v) > 710 else 1.0 / math.sinh(v)


def SECH(x: float) -> float | ExcelError:
    v = float(x)
    return 0.0 if abs(v) > 710 else 1.0 / math.cosh(v)


def ACOT(x: float) -> float:
    return math.pi / 2 - math.atan(float(x))


def ACOTH(x: float) -> float | ExcelError:
    v = float(x)
    if abs(v) <= 1:
        return ExcelError.NUM
    return 0.5 * math.log((v + 1) / (v - 1))


def SQRTPI(x: float) -> float | ExcelError:
    v = float(x)
    return ExcelError.NUM if v < 0 else math.sqrt(v * math.pi)


def FACTDOUBLE(n: int) -> float | ExcelError:
    k = int(float(n))
    if k < -1:
        return ExcelError.NUM
    out = 1.0
    while k > 1:
        out *= k
        k -= 2
        if math.isinf(out):
            return ExcelError.NUM
    return out


def SERIESSUM(x: float, n: float, m: float, coefficients: Any) -> float | ExcelError:
    """=SERIESSUM(x, n, m, coefficients) -> sum of a_i * x^(n + i*m)."""
    coeffs = _as_vec(coefficients).data
    if any(isinstance(a, ExcelError) for a in coeffs):
        return next(a for a in coeffs if isinstance(a, ExcelError))
    if any(not _is_num(a) for a in coeffs):
        return ExcelError.VALUE
    if isinstance(x, bool):
        return ExcelError.VALUE
    xv, nv, mv = float(x), float(n), float(m)
    powers = [nv + i * mv for i in range(len(coeffs))]
    if xv == 0 and any(p <= 0 for p in powers):
        return ExcelError.NUM  # 0^0, as POWER
    return float(sum(float(a) * xv**p for a, p in zip(coeffs, powers, strict=True)))


def GAUSS(z: float) -> float:
    """=GAUSS(z) -> probability a standard normal lies between the mean and z."""
    return _norm_cdf(float(z)) - 0.5


def ERF_PRECISE(x: float) -> float:
    return math.erf(float(x))


def ERFC_PRECISE(x: float) -> float:
    return math.erfc(float(x))


def _precise(x: float, significance: float, mode: str) -> float | ExcelError:
    """CEILING.PRECISE/FLOOR.PRECISE: the sign of ``significance`` is ignored."""
    return _to_multiple(x, abs(float(significance)), mode)


def CEILING_PRECISE(x: float, significance: float = 1.0) -> float | ExcelError:
    return _precise(x, significance, ROUND_CEILING)


def FLOOR_PRECISE(x: float, significance: float = 1.0) -> float | ExcelError:
    return _precise(x, significance, ROUND_FLOOR)


# -- matrices --


def _matrix(v: Any) -> list[list[float]] | ExcelError:
    """A numeric 2D array as rows; text, blanks or logicals are #VALUE!."""
    vec = _as_vec(v)
    rows, cols = vec.shape
    for x in vec.data:
        if isinstance(x, ExcelError):
            return x
        if not _is_num(x):
            return ExcelError.VALUE
    return [[float(vec.data[r * cols + c]) for c in range(cols)] for r in range(rows)]


def MMULT(array1: Any, array2: Any) -> Vec | ExcelError:
    a, b = _matrix(array1), _matrix(array2)
    if isinstance(a, ExcelError):
        return a
    if isinstance(b, ExcelError):
        return b
    if len(a[0]) != len(b):
        return ExcelError.VALUE
    if _array_too_big(len(a), len(b[0])):
        return ExcelError.NUM
    out = [
        math.fsum(a[i][k] * b[k][j] for k in range(len(b)))
        for i in range(len(a))
        for j in range(len(b[0]))
    ]
    if not all(math.isfinite(v) for v in out):
        return ExcelError.NUM
    return Vec(out, cols=len(b[0]))


def _lu(m: list[list[float]]) -> tuple[list[list[float]], list[int], int] | None:
    """LU decomposition with partial pivoting: (LU, row order, sign), or
    None for a singular matrix."""
    n = len(m)
    a = [row[:] for row in m]
    perm = list(range(n))
    sign = 1
    for k in range(n):
        p = max(range(k, n), key=lambda i: abs(a[i][k]))
        if a[p][k] == 0:
            return None
        if p != k:
            a[k], a[p] = a[p], a[k]
            perm[k], perm[p] = perm[p], perm[k]
            sign = -sign
        for i in range(k + 1, n):
            a[i][k] /= a[k][k]
            for j in range(k + 1, n):
                a[i][j] -= a[i][k] * a[k][j]
    return a, perm, sign


def MDETERM(array: Any) -> float | ExcelError:
    m = _matrix(array)
    if isinstance(m, ExcelError):
        return m
    if len(m) != len(m[0]):
        return ExcelError.VALUE
    lu = _lu(m)
    if lu is None:
        return 0.0
    a, _, sign = lu
    det = float(sign)
    for i in range(len(a)):
        det *= a[i][i]
    return det


def MINVERSE(array: Any) -> Vec | ExcelError:
    m = _matrix(array)
    if isinstance(m, ExcelError):
        return m
    n = len(m)
    if n != len(m[0]):
        return ExcelError.VALUE
    lu = _lu(m)
    if lu is None:
        return ExcelError.NUM
    a, perm, _ = lu
    out = [[0.0] * n for _ in range(n)]
    for col in range(n):
        y = [1.0 if perm[i] == col else 0.0 for i in range(n)]
        for i in range(n):
            y[i] -= sum(a[i][k] * y[k] for k in range(i))
        for i in range(n - 1, -1, -1):
            y[i] = (y[i] - sum(a[i][k] * y[k] for k in range(i + 1, n))) / a[i][i]
        for i in range(n):
            out[i][col] = y[i]
    return Vec([v for row in out for v in row], cols=n)


def MUNIT(dimension: int) -> Vec | ExcelError:
    n = int(float(dimension))
    if n < 1:
        return ExcelError.VALUE
    if _array_too_big(n, n):
        return ExcelError.NUM
    return Vec([1.0 if i == j else 0.0 for i in range(n) for j in range(n)], cols=n)


# -- statistics --


def BINOM_DIST_RANGE(
    trials: int, probability_s: float, number_s: int, number_s2: float = math.nan
) -> float | ExcelError:
    # NaN marks number_s2 left out; a blank cell passed for it reads as 0.
    n, p, s = int(float(trials)), float(probability_s), int(float(number_s))
    s2 = s if math.isnan(number_s2) else int(float(number_s2))
    if n < 0 or n >= _BINOM_MAX_TRIALS or not 0 <= p <= 1 or not 0 <= s <= n or not s <= s2 <= n:
        return ExcelError.NUM
    if s2 - s < _CDF_TERMS:
        return math.fsum(_binom_pmf(k, n, p) for k in range(s, s2 + 1))
    return _binom_cdf(s2, n, p) - _binom_cdf(s - 1, n, p)


def PERCENTRANK_INC(rng: Vec, x: float, significance: int = 3) -> float | ExcelError:
    return PERCENTRANK(rng, x, significance)


def PERCENTRANK_EXC(rng: Vec, x: float, significance: int = 3) -> float | ExcelError:
    """=PERCENTRANK.EXC(array, x, [significance]): rank/(n+1), interpolated."""
    data = sorted(_vec_data(rng))
    n = len(data)
    sig = int(float(significance))
    if sig < 1:
        return ExcelError.NUM
    xv = float(x)
    if n == 0 or xv < data[0] or xv > data[-1]:
        return ExcelError.NA
    lo = max(i for i, v in enumerate(data) if v <= xv)
    if data[lo] == xv:
        pos = float(lo + 1)
    else:
        a, b = data[lo], data[lo + 1]
        pos = lo + 1 + (xv - a) / (b - a)
    factor = 10.0**sig
    return math.floor(pos / (n + 1) * factor + 1e-9) / factor


def _a_values(args: tuple[Any, ...]) -> list[float] | ExcelError:
    """VARA/STDEVA values: text in a reference is 0, a logical 0 or 1."""
    vals: list[float] = []
    for v in _flatten(args):
        if isinstance(v, ExcelError):
            return v
        if v is not None:
            vals.append(_coerce_a(v))
    return vals


def VARA(*args: Any) -> float | ExcelError:
    vals = _a_values(args)
    if isinstance(vals, ExcelError):
        return vals
    return ExcelError.DIV0 if len(vals) < 2 else statistics.variance(vals)


def VARPA(*args: Any) -> float | ExcelError:
    vals = _a_values(args)
    if isinstance(vals, ExcelError):
        return vals
    return ExcelError.DIV0 if not vals else statistics.pvariance(vals)


def STDEVA(*args: Any) -> float | ExcelError:
    v = VARA(*args)
    return v if isinstance(v, ExcelError) else math.sqrt(v)


def STDEVPA(*args: Any) -> float | ExcelError:
    v = VARPA(*args)
    return v if isinstance(v, ExcelError) else math.sqrt(v)


# -- finance --


def FVSCHEDULE(principal: float, schedule: Any) -> float | ExcelError:
    out = float(principal)
    for r in _as_vec(schedule).data:
        if isinstance(r, ExcelError):
            return r
        if r is None:
            continue
        if not _is_num(r):
            return ExcelError.VALUE
        out *= 1 + float(r)
    return out


# -- engineering: Bessel functions --
#
# Excel's values match the polynomial approximations of Numerical Recipes in C
# (2nd ed., section 6.5): BESSELJ(0,0) is 57568490574/57568490411, not 1.


def _bessj0(x: float) -> float:
    ax = abs(x)
    if ax < 8.0:
        y = x * x
        n = 57568490574.0 + y * (
            -13362590354.0
            + y * (651619640.7 + y * (-11214424.18 + y * (77392.33017 + y * (-184.9052456))))
        )
        d = 57568490411.0 + y * (
            1029532985.0 + y * (9494680.718 + y * (59272.64853 + y * (267.8532712 + y)))
        )
        return n / d
    z = 8.0 / ax
    y = z * z
    xx = ax - 0.785398164
    p = 1.0 + y * (
        -0.1098628627e-2 + y * (0.2734510407e-4 + y * (-0.2073370639e-5 + y * 0.2093887211e-6))
    )
    q = -0.1562499995e-1 + y * (
        0.1430488765e-3 + y * (-0.6911147651e-5 + y * (0.7621095161e-6 - y * 0.934935152e-7))
    )
    return math.sqrt(0.636619772 / ax) * (math.cos(xx) * p - z * math.sin(xx) * q)


def _bessj1(x: float) -> float:
    ax = abs(x)
    if ax < 8.0:
        y = x * x
        n = x * (
            72362614232.0
            + y
            * (
                -7895059235.0
                + y * (242396853.1 + y * (-2972611.439 + y * (15704.48260 + y * (-30.16036606))))
            )
        )
        d = 144725228442.0 + y * (
            2300535178.0 + y * (18583304.74 + y * (99447.43394 + y * (376.9991397 + y)))
        )
        return n / d
    z = 8.0 / ax
    y = z * z
    xx = ax - 2.356194491
    p = 1.0 + y * (
        0.183105e-2 + y * (-0.3516396496e-4 + y * (0.2457520174e-5 + y * (-0.240337019e-6)))
    )
    q = 0.04687499995 + y * (
        -0.2002690873e-3 + y * (0.8449199096e-5 + y * (-0.88228987e-6 + y * 0.105787412e-6))
    )
    ans = math.sqrt(0.636619772 / ax) * (math.cos(xx) * p - z * math.sin(xx) * q)
    return -ans if x < 0 else ans


def _bessj(n: int, x: float) -> float:
    if n == 0:
        return _bessj0(x)
    if n == 1:
        return _bessj1(x)
    ax = abs(x)
    if ax == 0:
        return 0.0
    tox = 2.0 / ax
    if ax > n:
        bjm, bj = _bessj0(ax), _bessj1(ax)
        for j in range(1, n):
            bjm, bj = bj, j * tox * bj - bjm
        ans = bj
    else:
        m = 2 * ((n + int(math.sqrt(40.0 * n))) // 2)
        jsum = False
        bjp = ans = total = 0.0
        bj = 1.0
        for j in range(m, 0, -1):
            bjm = j * tox * bj - bjp
            bjp, bj = bj, bjm
            if abs(bj) > 1e10:
                bj *= 1e-10
                bjp *= 1e-10
                ans *= 1e-10
                total *= 1e-10
            if jsum:
                total += bj
            jsum = not jsum
            if j == n:
                ans = bjp
        total = 2.0 * total - bj
        ans /= total
    return -ans if x < 0 and n % 2 else ans


def _bessy0(x: float) -> float:
    if x < 8.0:
        y = x * x
        n = -2957821389.0 + y * (
            7062834065.0
            + y * (-512359803.6 + y * (10879881.29 + y * (-86327.92757 + y * 228.4622733)))
        )
        d = 40076544269.0 + y * (
            745249964.8 + y * (7189466.438 + y * (47447.26470 + y * (226.1030244 + y)))
        )
        return n / d + 0.636619772 * _bessj0(x) * math.log(x)
    z = 8.0 / x
    y = z * z
    xx = x - 0.785398164
    p = 1.0 + y * (
        -0.1098628627e-2 + y * (0.2734510407e-4 + y * (-0.2073370639e-5 + y * 0.2093887211e-6))
    )
    q = -0.1562499995e-1 + y * (
        0.1430488765e-3 + y * (-0.6911147651e-5 + y * (0.7621095161e-6 + y * (-0.934945152e-7)))
    )
    return math.sqrt(0.636619772 / x) * (math.sin(xx) * p + z * math.cos(xx) * q)


def _bessy1(x: float) -> float:
    if x < 8.0:
        y = x * x
        n = x * (
            -0.4900604943e13
            + y
            * (
                0.1275274390e13
                + y
                * (
                    -0.5153438139e11
                    + y * (0.7349264551e9 + y * (-0.4237922726e7 + y * 0.8511937935e4))
                )
            )
        )
        d = 0.2499580570e14 + y * (
            0.4244419664e12
            + y
            * (
                0.3733650367e10
                + y * (0.2245904002e8 + y * (0.1020426050e6 + y * (0.3549632885e3 + y)))
            )
        )
        return n / d + 0.636619772 * (_bessj1(x) * math.log(x) - 1.0 / x)
    z = 8.0 / x
    y = z * z
    xx = x - 2.356194491
    p = 1.0 + y * (
        0.183105e-2 + y * (-0.3516396496e-4 + y * (0.2457520174e-5 + y * (-0.240337019e-6)))
    )
    q = 0.04687499995 + y * (
        -0.2002690873e-3 + y * (0.8449199096e-5 + y * (-0.88228987e-6 + y * 0.105787412e-6))
    )
    return math.sqrt(0.636619772 / x) * (math.sin(xx) * p + z * math.cos(xx) * q)


def _bessy(n: int, x: float) -> float:
    if n == 0:
        return _bessy0(x)
    by_m, by = _bessy0(x), _bessy1(x)
    tox = 2.0 / x
    for j in range(1, n):
        by_m, by = by, j * tox * by - by_m
    return by


def _bessi0(x: float) -> float:
    ax = abs(x)
    if ax < 3.75:
        y = (x / 3.75) ** 2
        return 1.0 + y * (
            3.5156229
            + y
            * (3.0899424 + y * (1.2067492 + y * (0.2659732 + y * (0.360768e-1 + y * 0.45813e-2))))
        )
    y = 3.75 / ax
    return (math.exp(ax) / math.sqrt(ax)) * (
        0.39894228
        + y
        * (
            0.1328592e-1
            + y
            * (
                0.225319e-2
                + y
                * (
                    -0.157565e-2
                    + y
                    * (
                        0.916281e-2
                        + y
                        * (
                            -0.2057706e-1
                            + y * (0.2635537e-1 + y * (-0.1647633e-1 + y * 0.392377e-2))
                        )
                    )
                )
            )
        )
    )


def _bessi1(x: float) -> float:
    ax = abs(x)
    if ax < 3.75:
        y = (x / 3.75) ** 2
        ans = ax * (
            0.5
            + y
            * (
                0.87890594
                + y
                * (
                    0.51498869
                    + y * (0.15084934 + y * (0.2658733e-1 + y * (0.301532e-2 + y * 0.32411e-3)))
                )
            )
        )
    else:
        y = 3.75 / ax
        ans = 0.2282967e-1 + y * (-0.2895312e-1 + y * (0.1787654e-1 - y * 0.420059e-2))
        ans = 0.39894228 + y * (
            -0.3988024e-1 + y * (-0.362018e-2 + y * (0.163801e-2 + y * (-0.1031555e-1 + y * ans)))
        )
        ans *= math.exp(ax) / math.sqrt(ax)
    return -ans if x < 0 else ans


def _bessi(n: int, x: float) -> float:
    if n == 0:
        return _bessi0(x)
    if n == 1:
        return _bessi1(x)
    if x == 0:
        return 0.0
    tox = 2.0 / abs(x)
    bip = ans = 0.0
    bi = 1.0
    for j in range(2 * (n + int(math.sqrt(40.0 * n))), 0, -1):
        bim = bip + j * tox * bi
        bip, bi = bi, bim
        if abs(bi) > 1e10:
            ans *= 1e-10
            bi *= 1e-10
            bip *= 1e-10
        if j == n:
            ans = bip
    ans *= _bessi0(x) / bi
    return -ans if x < 0 and n % 2 else ans


def _bessk0(x: float) -> float:
    if x <= 2.0:
        y = x * x / 4.0
        return (-math.log(x / 2.0) * _bessi0(x)) + (
            -0.57721566
            + y
            * (
                0.42278420
                + y
                * (
                    0.23069756
                    + y * (0.3488590e-1 + y * (0.262698e-2 + y * (0.10750e-3 + y * 0.74e-5)))
                )
            )
        )
    y = 2.0 / x
    return (math.exp(-x) / math.sqrt(x)) * (
        1.25331414
        + y
        * (
            -0.7832358e-1
            + y
            * (
                0.2189568e-1
                + y * (-0.1062446e-1 + y * (0.587872e-2 + y * (-0.251540e-2 + y * 0.53208e-3)))
            )
        )
    )


def _bessk1(x: float) -> float:
    if x <= 2.0:
        y = x * x / 4.0
        return (math.log(x / 2.0) * _bessi1(x)) + (1.0 / x) * (
            1.0
            + y
            * (
                0.15443144
                + y
                * (
                    -0.67278579
                    + y
                    * (-0.18156897 + y * (-0.1919402e-1 + y * (-0.110404e-2 + y * (-0.4686e-4))))
                )
            )
        )
    y = 2.0 / x
    return (math.exp(-x) / math.sqrt(x)) * (
        1.25331414
        + y
        * (
            0.23498619
            + y
            * (
                -0.3655620e-1
                + y * (0.1504268e-1 + y * (-0.780353e-2 + y * (0.325614e-2 + y * (-0.68245e-3))))
            )
        )
    )


def _bessk(n: int, x: float) -> float:
    if n == 0:
        return _bessk0(x)
    bkm, bk = _bessk0(x), _bessk1(x)
    tox = 2.0 / x
    for j in range(1, n):
        bkm, bk = bk, bkm + j * tox * bk
    return bk


def _bessel(fn: Any, x: float, n: float, positive_x: bool) -> float | ExcelError:
    xv, order = float(x), int(float(n))
    if order < 0 or (positive_x and xv <= 0):
        return ExcelError.NUM
    try:
        out = fn(order, xv)
    except (OverflowError, ValueError, ZeroDivisionError):
        return ExcelError.NUM
    return ExcelError.NUM if not math.isfinite(out) else out


def BESSELJ(x: float, n: float) -> float | ExcelError:
    return _bessel(_bessj, x, n, False)


def BESSELY(x: float, n: float) -> float | ExcelError:
    return _bessel(_bessy, x, n, True)


def BESSELI(x: float, n: float) -> float | ExcelError:
    return _bessel(_bessi, x, n, False)


def BESSELK(x: float, n: float) -> float | ExcelError:
    return _bessel(_bessk, x, n, True)


# -- text: regular expressions and value-to-text --


def _regex(pattern: Any, case_sensitivity: Any) -> re.Pattern[str] | ExcelError:
    flags = re.IGNORECASE if int(float(case_sensitivity or 0)) == 1 else 0
    try:
        return re.compile(_text(pattern), flags)
    except re.error:
        return ExcelError.VALUE


def REGEXTEST(text: Any, pattern: Any, case_sensitivity: Any = 0) -> bool | ExcelError:
    rx = _regex(pattern, case_sensitivity)
    return rx if isinstance(rx, ExcelError) else rx.search(_text(text)) is not None


def REGEXEXTRACT(text: Any, pattern: Any, return_mode: Any = 0, case_sensitivity: Any = 0) -> Any:
    """0: the first match. 1: every match, as a row. 2: the first match's
    capture groups, as a row. No match is #N/A."""
    rx = _regex(pattern, case_sensitivity)
    if isinstance(rx, ExcelError):
        return rx
    s, mode = _text(text), int(float(return_mode or 0))
    if mode == 0:
        m = rx.search(s)
        return m.group(0) if m else ExcelError.NA
    if mode == 1:
        found = [m.group(0) for m in rx.finditer(s)]
        return Vec(found, cols=len(found)) if found else ExcelError.NA
    if mode == 2:
        m = rx.search(s)
        if m is None:
            return ExcelError.NA
        groups = [g if g is not None else "" for g in m.groups()] or [m.group(0)]
        return Vec(groups, cols=len(groups))
    return ExcelError.VALUE


def REGEXREPLACE(
    text: Any, pattern: Any, replacement: Any, occurrence: Any = 0, case_sensitivity: Any = 0
) -> str | ExcelError:
    """Replace every match, or the ``occurrence``-th (negative counts from the end).
    ``$1`` in the replacement is a capture group."""
    rx = _regex(pattern, case_sensitivity)
    if isinstance(rx, ExcelError):
        return rx
    s, k = _text(text), int(float(occurrence or 0))
    repl = re.sub(r"\$(\d+)", r"\\g<\1>", _text(replacement).replace("\\", "\\\\"))
    if k == 0:
        return rx.sub(repl, s)
    matches = list(rx.finditer(s))
    idx = k - 1 if k > 0 else len(matches) + k
    if not 0 <= idx < len(matches):
        return s
    m = matches[idx]
    return s[: m.start()] + m.expand(repl) + s[m.end() :]


def _strict_text(v: Any) -> str:
    if isinstance(v, str):
        return '"' + v.replace('"', '""') + '"'
    return _text(v)


def VALUETOTEXT(value: Any, format: Any = 0) -> str | ExcelError:  # noqa: A002 -- Excel's name
    fmt = int(float(format or 0))
    if fmt not in (0, 1):
        return ExcelError.VALUE
    if value is None:
        return ""
    return _strict_text(value) if fmt == 1 else _text(value)


def ARRAYTOTEXT(array: Any, format: Any = 0) -> str | ExcelError:  # noqa: A002 -- Excel's name
    fmt = int(float(format or 0))
    if fmt not in (0, 1):
        return ExcelError.VALUE
    vec = _as_vec(array)

    def show(v: Any) -> str:
        if v is None:
            return ""
        return _strict_text(v) if fmt == 1 else _text(v)

    if fmt == 0:
        return ", ".join(show(v) for v in vec.data)
    rows, cols = vec.shape
    return (
        "{"
        + ";".join(",".join(show(vec.data[r * cols + c]) for c in range(cols)) for r in range(rows))
        + "}"
    )


_NO_ARG = object()


def HYPERLINK(link_location: Any, friendly_name: Any = _NO_ARG) -> Any:
    """=HYPERLINK(link, [name]) -> the text the cell shows; no link is opened.
    A blank cell for name shows 0, as in Excel."""
    if friendly_name is _NO_ARG:
        return link_location
    return 0.0 if friendly_name is None else friendly_name


# -- lookup: SORTBY --


def SORTBY(array: Any, *by: Any) -> Vec | ExcelError:
    """=SORTBY(array, by_array1, [order1], ...): sort rows by one or more
    columns of keys, or columns by rows of keys."""
    vec = _as_vec(array)
    rows, cols = vec.shape
    if not by:
        return ExcelError.VALUE
    keys: list[tuple[list[Any], bool]] = []
    by_cols: bool | None = None
    for i in range(0, len(by), 2):
        k = _as_vec(by[i])
        order = int(float(by[i + 1])) if i + 1 < len(by) and by[i + 1] is not None else 1
        if order not in (1, -1):
            return ExcelError.VALUE
        kr, kc = k.shape
        if kc == 1 and kr == rows:
            this = False
        elif kr == 1 and kc == cols:
            this = True
        else:
            return ExcelError.VALUE
        if by_cols is not None and this != by_cols:
            return ExcelError.VALUE
        by_cols = this
        keys.append((k.data, order == -1))
    n = cols if by_cols else rows
    order_idx = list(range(n))
    for data, desc in reversed(keys):  # stable sorts, last key first
        ranked = _sort_order([data[i] for i in order_idx], desc)
        order_idx = [order_idx[i] for i in ranked]
    if by_cols:
        out = [vec.data[r * cols + c] for r in range(rows) for c in order_idx]
    else:
        out = [vec.data[r * cols + c] for r in order_idx for c in range(cols)]
    return Vec(out, cols=cols)


# -- Builtins dict for registration --

BUILTINS: dict[str, Any] = {
    # Found missing by the 2026-10-24 corpus run.
    "COT": COT,
    "CSC": CSC,
    "SEC": SEC,
    "COTH": COTH,
    "CSCH": CSCH,
    "SECH": SECH,
    "ACOT": ACOT,
    "ACOTH": ACOTH,
    "SQRTPI": SQRTPI,
    "FACTDOUBLE": FACTDOUBLE,
    "SERIESSUM": SERIESSUM,
    "GAUSS": GAUSS,
    "ERF.PRECISE": ERF_PRECISE,
    "ERFC.PRECISE": ERFC_PRECISE,
    "CEILING.PRECISE": CEILING_PRECISE,
    "ISO.CEILING": CEILING_PRECISE,
    "FLOOR.PRECISE": FLOOR_PRECISE,
    "MMULT": MMULT,
    "MDETERM": MDETERM,
    "MINVERSE": MINVERSE,
    "MUNIT": MUNIT,
    "BINOM.DIST.RANGE": BINOM_DIST_RANGE,
    "PERCENTRANK.INC": PERCENTRANK_INC,
    "PERCENTRANK.EXC": PERCENTRANK_EXC,
    "VARA": VARA,
    "VARPA": VARPA,
    "STDEVA": STDEVA,
    "STDEVPA": STDEVPA,
    "FVSCHEDULE": FVSCHEDULE,
    "BESSELJ": BESSELJ,
    "BESSELY": BESSELY,
    "BESSELI": BESSELI,
    "BESSELK": BESSELK,
    "REGEXTEST": REGEXTEST,
    "REGEXEXTRACT": REGEXEXTRACT,
    "REGEXREPLACE": REGEXREPLACE,
    "VALUETOTEXT": VALUETOTEXT,
    "ARRAYTOTEXT": ARRAYTOTEXT,
    "HYPERLINK": HYPERLINK,
    "SORTBY": SORTBY,
    "ODDFPRICE": ODDFPRICE,
    "ODDLPRICE": ODDLPRICE,
    "ODDFYIELD": ODDFYIELD,
    "ODDLYIELD": ODDLYIELD,
    # Logical
    "IF": IF,
    "AND": AND,
    "OR": OR,
    "NOT": NOT,
    "IFERROR": IFERROR,
    # Math
    "ROUND": ROUND,
    "ROUNDUP": ROUNDUP,
    "ROUNDDOWN": ROUNDDOWN,
    # Override the engine's PYTHON-mode INT and lowercase math.* names.
    "INT": INT,
    "LOG": LOG,
    "LN": LN,
    "PI": PI,
    "ATAN2": ATAN2,
    "MOD": MOD,
    "POWER": POWER,
    "SIGN": SIGN,
    # Aggregates
    "AVERAGE": AVERAGE,
    "MEDIAN": MEDIAN,
    "SUMPRODUCT": SUMPRODUCT,
    "LARGE": LARGE,
    "SMALL": SMALL,
    # Conditional aggregates
    "SUMIF": SUMIF,
    "COUNTIF": COUNTIF,
    "AVERAGEIF": AVERAGEIF,
    # Lookup
    "VLOOKUP": VLOOKUP,
    "HLOOKUP": HLOOKUP,
    "INDEX": INDEX,
    "MATCH": MATCH,
    # Text
    "CONCATENATE": CONCATENATE,
    "CONCAT": CONCAT,
    "LEFT": LEFT,
    "RIGHT": RIGHT,
    "MID": MID,
    "LEN": LEN,
    "TRIM": TRIM,
    "UPPER": UPPER,
    "LOWER": LOWER,
    "PROPER": PROPER,
    "SUBSTITUTE": SUBSTITUTE,
    "REPT": REPT,
    "EXACT": EXACT,
    "FIND": FIND,
    "SEARCH": SEARCH,
    "REPLACE": REPLACE,
    "TEXTJOIN": TEXTJOIN,
    "CHAR": CHAR,
    "CODE": CODE,
    "VALUE": VALUE,
    "TEXT": TEXT,
    # Date and time
    "NOW": NOW,
    "TODAY": TODAY,
    "DATE": DATE,
    "TIME": TIME,
    "DATEVALUE": DATEVALUE,
    "TIMEVALUE": TIMEVALUE,
    "YEAR": YEAR,
    "MONTH": MONTH,
    "DAY": DAY,
    "HOUR": HOUR,
    "MINUTE": MINUTE,
    "SECOND": SECOND,
    "WEEKDAY": WEEKDAY,
    "EDATE": EDATE,
    "EOMONTH": EOMONTH,
    "DATEDIF": DATEDIF,
    "NETWORKDAYS": NETWORKDAYS,
    "WORKDAY": WORKDAY,
    # Information
    "ISNUMBER": ISNUMBER,
    "ISTEXT": ISTEXT,
    "ISBLANK": ISBLANK,
    "ISERROR": ISERROR,
    "ISNA": ISNA,
    "ISERR": ISERR,
    "ISLOGICAL": ISLOGICAL,
    "ISEVEN": ISEVEN,
    "ISODD": ISODD,
    "NA": NA,
    "N": N,
    # Multi-criteria aggregates
    "SUMIFS": SUMIFS,
    "COUNTIFS": COUNTIFS,
    "AVERAGEIFS": AVERAGEIFS,
    "MAXIFS": MAXIFS,
    "MINIFS": MINIFS,
    # Statistical
    "STDEV": STDEV,
    "STDEVP": STDEVP,
    "VAR": VAR,
    "VARP": VARP,
    "CORREL": CORREL,
    "COVAR": COVAR,
    "RANK": RANK,
    "PERCENTILE": PERCENTILE,
    "QUARTILE": QUARTILE,
    "MODE": MODE,
    "GEOMEAN": GEOMEAN,
    "HARMEAN": HARMEAN,
    # Financial
    "PV": PV,
    "FV": FV,
    "PMT": PMT,
    "NPER": NPER,
    "RATE": RATE,
    "NPV": NPV,
    "IRR": IRR,
    "IPMT": IPMT,
    "PPMT": PPMT,
    # Math (Tier 2)
    "CEILING": CEILING,
    "FLOOR": FLOOR,
    "MROUND": MROUND,
    "ODD": ODD,
    "EVEN": EVEN,
    "FACT": FACT,
    "GCD": GCD,
    "LCM": LCM,
    "TRUNC": TRUNC,
    # Logical (Tier 2)
    "IFS": IFS,
    "SWITCH": SWITCH,
    "IFNA": IFNA,
    "XOR": XOR,
    # Reference (Tier 2 subset)
    "CHOOSE": CHOOSE,
    # Raw-args (receive AST nodes via evaluator's RAW_ARG_FUNCS path)
    "ROW": ROW,
    "COLUMN": COLUMN,
    "ROWS": ROWS,
    "COLUMNS": COLUMNS,
    # Reference functions (raw-args; OFFSET returns a Reference value)
    "OFFSET": OFFSET,
    "INDIRECT": INDIRECT,
    "SUBTOTAL": SUBTOTAL,
    "AGGREGATE": AGGREGATE,
    "CELL": CELL,
    "SINGLE": SINGLE,
    "TRIMRANGE": TRIMRANGE,
    "_TRO_LEADING": _trim_ref(1),
    "_TRO_TRAILING": _trim_ref(2),
    "_TRO_ALL": _trim_ref(3),
    "ISOMITTED": ISOMITTED,
    "ANCHORARRAY": ANCHORARRAY,
    "SHEET": SHEET,
    "SHEETS": SHEETS,
    "FORMULATEXT": FORMULATEXT,
    "AREAS": AREAS,
    "LOOKUP": LOOKUP,
    # Tier 3 -- aggregates
    "COUNTA": COUNTA,
    "COUNTBLANK": COUNTBLANK,
    "PRODUCT": PRODUCT,
    "AVERAGEA": AVERAGEA,
    "MAXA": MAXA,
    "MINA": MINA,
    # Tier 3 -- modern stat name aliases
    "STDEV.S": STDEV,
    "STDEV.P": STDEVP,
    "VAR.S": VAR,
    "VAR.P": VARP,
    "MODE.SNGL": MODE,
    "MODE.MULT": MODE_MULT,
    "COVARIANCE.P": COVARIANCE_P,
    "COVARIANCE.S": COVARIANCE_S,
    "PERCENTILE.INC": PERCENTILE,
    "PERCENTILE.EXC": PERCENTILE_EXC,
    "QUARTILE.INC": QUARTILE,
    "QUARTILE.EXC": QUARTILE_EXC,
    "RANK.EQ": RANK,
    "RANK.AVG": RANK_AVG,
    # Tier 3 -- additional stats
    "AVEDEV": AVEDEV,
    "DEVSQ": DEVSQ,
    "SLOPE": SLOPE,
    "INTERCEPT": INTERCEPT,
    "RSQ": RSQ,
    "STEYX": STEYX,
    "SKEW": SKEW,
    "KURT": KURT,
    "PERCENTRANK": PERCENTRANK,
    # Tier 3 -- dates
    "DAYS": DAYS,
    "DAYS360": DAYS360,
    "WEEKNUM": WEEKNUM,
    "ISOWEEKNUM": ISOWEEKNUM,
    "YEARFRAC": YEARFRAC,
    # Tier 3 -- information
    "ERROR.TYPE": ERROR_TYPE,
    "TYPE": TYPE,
    "ISFORMULA": ISFORMULA,
    "ISREF": ISREF,
    "ISNONTEXT": ISNONTEXT,
    # Tier 3 -- text
    "CLEAN": CLEAN,
    "ENCODEURL": ENCODEURL,
    "NUMBERVALUE": NUMBERVALUE,
    "FIXED": FIXED,
    "DOLLAR": DOLLAR,
    "T": T,
    "UNICHAR": UNICHAR,
    "UNICODE": UNICODE,
    # Tier 3 -- math
    "COMBIN": COMBIN,
    "COMBINA": COMBINA,
    "PERMUT": PERMUT,
    "PERMUTATIONA": PERMUTATIONA,
    "MULTINOMIAL": MULTINOMIAL,
    "QUOTIENT": QUOTIENT,
    "CEILING.MATH": CEILING_MATH,
    "FLOOR.MATH": FLOOR_MATH,
    "RADIANS": RADIANS,
    "DEGREES": DEGREES,
    # Tier 3 -- paired sums
    "SUMSQ": SUMSQ,
    "SUMX2MY2": SUMX2MY2,
    "SUMX2PY2": SUMX2PY2,
    "SUMXMY2": SUMXMY2,
    # Tier 3 -- hyperbolic
    "SINH": SINH,
    "COSH": COSH,
    "TANH": TANH,
    "ASINH": ASINH,
    "ACOSH": ACOSH,
    "ATANH": ATANH,
    # Tier 3 -- bitwise
    "BITAND": BITAND,
    "BITOR": BITOR,
    "BITXOR": BITXOR,
    "BITLSHIFT": BITLSHIFT,
    "BITRSHIFT": BITRSHIFT,
    # Tier 3 -- random (volatile)
    "RAND": RAND,
    "RANDBETWEEN": RANDBETWEEN,
    # Reference
    "ADDRESS": ADDRESS,
    # Excel 365 array functions (1D / scalar return)
    "XLOOKUP": XLOOKUP,
    "XMATCH": XMATCH,
    "FILTER": FILTER,
    "SORT": SORT,
    "UNIQUE": UNIQUE,
    "SEQUENCE": SEQUENCE,
    "RANDARRAY": RANDARRAY,
    # Excel 365 reshape / 2D array
    "TRANSPOSE": TRANSPOSE,
    "CHOOSEROWS": CHOOSEROWS,
    "CHOOSECOLS": CHOOSECOLS,
    "TOROW": TOROW,
    "TOCOL": TOCOL,
    "WRAPROWS": WRAPROWS,
    "WRAPCOLS": WRAPCOLS,
    "EXPAND": EXPAND,
    "TAKE": TAKE,
    "DROP": DROP,
    "VSTACK": VSTACK,
    "HSTACK": HSTACK,
    # Tier 4 -- financial
    "SLN": SLN,
    "SYD": SYD,
    "DB": DB,
    "DDB": DDB,
    "VDB": VDB,
    "EFFECT": EFFECT,
    "NOMINAL": NOMINAL,
    "CUMIPMT": CUMIPMT,
    "CUMPRINC": CUMPRINC,
    "MIRR": MIRR,
    "XNPV": XNPV,
    "XIRR": XIRR,
    # Tier 4 -- statistical distributions
    "NORM.DIST": NORM_DIST,
    "NORM.INV": NORM_INV,
    "NORM.S.DIST": NORM_S_DIST,
    "NORM.S.INV": NORM_S_INV,
    "T.DIST": T_DIST,
    "T.DIST.2T": T_DIST_2T,
    "T.DIST.RT": T_DIST_RT,
    "T.INV": T_INV,
    "T.INV.2T": T_INV_2T,
    "BINOM.DIST": BINOM_DIST,
    "POISSON.DIST": POISSON_DIST,
    "EXPON.DIST": EXPON_DIST,
    "CONFIDENCE.NORM": CONFIDENCE_NORM,
    # Legacy (pre-2010) aliases
    "NORMDIST": NORM_DIST,
    "NORMINV": NORM_INV,
    "NORMSDIST": lambda z: _norm_cdf(float(z)),
    "NORMSINV": NORM_S_INV,
    "TDIST": TDIST_LEGACY,
    "TINV": T_INV_2T,
    "BINOMDIST": BINOM_DIST,
    "POISSON": POISSON_DIST,
    "EXPONDIST": EXPON_DIST,
    "CONFIDENCE": CONFIDENCE_NORM,
    # Tier 4 -- math
    "ERF": ERF,
    "ERFC": ERFC,
    "GAMMA": GAMMA,
    "GAMMALN": GAMMALN,
    "GAMMALN.PRECISE": GAMMALN,
    "PHI": PHI,
    "STANDARDIZE": STANDARDIZE,
    # Tier 4 -- distributions (heavier)
    "F.DIST": F_DIST,
    "F.DIST.RT": F_DIST_RT,
    "F.INV": F_INV,
    "F.INV.RT": F_INV_RT,
    "CHISQ.DIST": CHISQ_DIST,
    "CHISQ.DIST.RT": CHISQ_DIST_RT,
    "CHISQ.INV": CHISQ_INV,
    "CHISQ.INV.RT": CHISQ_INV_RT,
    "CHISQ.TEST": CHISQ_TEST,
    "GAMMA.DIST": GAMMA_DIST,
    "GAMMA.INV": GAMMA_INV,
    "BETA.DIST": BETA_DIST,
    "BETA.INV": BETA_INV,
    "LOGNORM.DIST": LOGNORM_DIST,
    "LOGNORM.INV": LOGNORM_INV,
    "WEIBULL.DIST": WEIBULL_DIST,
    "HYPGEOM.DIST": HYPGEOM_DIST,
    "NEGBINOM.DIST": NEGBINOM_DIST,
    "BINOM.INV": BINOM_INV,
    "T.TEST": T_TEST,
    "Z.TEST": Z_TEST,
    "CONFIDENCE.T": CONFIDENCE_T,
    "PROB": PROB,
    # Pre-2010 legacy aliases
    "FDIST": F_DIST_RT,
    "FINV": F_INV_RT,
    "CHIDIST": CHISQ_DIST_RT,
    "CHIINV": CHISQ_INV_RT,
    "CHITEST": CHISQ_TEST,
    "GAMMADIST": GAMMA_DIST,
    "GAMMAINV": GAMMA_INV,
    "BETADIST": BETA_DIST,
    "BETAINV": BETA_INV,
    "LOGNORMDIST": LOGNORM_DIST,
    "LOGINV": LOGNORM_INV,
    "WEIBULL": WEIBULL_DIST,
    "HYPGEOMDIST": HYPGEOM_DIST,
    "NEGBINOMDIST": NEGBINOM_DIST,
    "CRITBINOM": BINOM_INV,
    "TTEST": T_TEST,
    "ZTEST": Z_TEST,
    # Tier 4 -- text parsing
    "TEXTSPLIT": TEXTSPLIT,
    "TEXTBEFORE": TEXTBEFORE,
    "TEXTAFTER": TEXTAFTER,
    # Tier 4 -- number-base conversion
    "DEC2BIN": DEC2BIN,
    "DEC2OCT": DEC2OCT,
    "DEC2HEX": DEC2HEX,
    "BIN2DEC": BIN2DEC,
    "OCT2DEC": OCT2DEC,
    "HEX2DEC": HEX2DEC,
    "BIN2OCT": BIN2OCT,
    "BIN2HEX": BIN2HEX,
    "OCT2BIN": OCT2BIN,
    "OCT2HEX": OCT2HEX,
    "HEX2BIN": HEX2BIN,
    "HEX2OCT": HEX2OCT,
    # Tier 4 -- scalar forecasting
    "FORECAST": FORECAST,
    "FORECAST.LINEAR": FORECAST_LINEAR,
    "TREND": TREND,
    "GROWTH": GROWTH,
    "LINEST": LINEST,
    "LOGEST": LOGEST,
    "FREQUENCY": FREQUENCY,
    # Tier 4 -- D-functions
    "DSUM": DSUM,
    "DAVERAGE": DAVERAGE,
    "DCOUNT": DCOUNT,
    "DCOUNTA": DCOUNTA,
    "DGET": DGET,
    "DMAX": DMAX,
    "DMIN": DMIN,
    "DPRODUCT": DPRODUCT,
    "DSTDEV": DSTDEV,
    "DSTDEVP": DSTDEVP,
    "DVAR": DVAR,
    "DVARP": DVARP,
    # Engineering -- comparison
    "DELTA": DELTA,
    "GESTEP": GESTEP,
    # Numeral conversion
    "ROMAN": ROMAN,
    "ARABIC": ARABIC,
    "BASE": BASE,
    "DECIMAL": DECIMAL,
    # Engineering -- complex numbers
    "COMPLEX": COMPLEX,
    "IMREAL": IMREAL,
    "IMAGINARY": IMAGINARY,
    "IMABS": IMABS,
    "IMARGUMENT": IMARGUMENT,
    "IMCONJUGATE": IMCONJUGATE,
    "IMSUM": IMSUM,
    "IMSUB": IMSUB,
    "IMPRODUCT": IMPRODUCT,
    "IMDIV": IMDIV,
    "IMPOWER": IMPOWER,
    "IMSQRT": IMSQRT,
    "IMEXP": IMEXP,
    "IMLN": IMLN,
    "IMLOG10": IMLOG10,
    "IMLOG2": IMLOG2,
    "IMSIN": IMSIN,
    "IMCOS": IMCOS,
    "IMTAN": IMTAN,
    "IMSINH": IMSINH,
    "IMCOSH": IMCOSH,
    "IMSEC": IMSEC,
    "IMCSC": IMCSC,
    "IMCOT": IMCOT,
    "IMSECH": IMSECH,
    "IMCSCH": IMCSCH,
    # Statistical -- fringe
    "FISHER": FISHER,
    "FISHERINV": FISHERINV,
    "TRIMMEAN": TRIMMEAN,
    "PEARSON": CORREL,
    "SKEW.P": SKEWP,
    "F.TEST": F_TEST,
    "FTEST": F_TEST,
    # Engineering -- unit conversion
    "CONVERT": CONVERT,
    # Date -- international weekend variants
    "NETWORKDAYS.INTL": NETWORKDAYS_INTL,
    "WORKDAY.INTL": WORKDAY_INTL,
    # Financial -- coupon period
    "COUPPCD": COUPPCD,
    "COUPNCD": COUPNCD,
    "COUPNUM": COUPNUM,
    "COUPDAYBS": COUPDAYBS,
    "COUPDAYSNC": COUPDAYSNC,
    "COUPDAYS": COUPDAYS,
    # Financial -- coupon bonds
    "PRICE": PRICE,
    "YIELD": YIELD,
    "DURATION": DURATION,
    "MDURATION": MDURATION,
    "ACCRINT": ACCRINT,
    "ACCRINTM": ACCRINTM,
    # Financial -- discounted / at-maturity securities
    "DISC": DISC,
    "PRICEDISC": PRICEDISC,
    "YIELDDISC": YIELDDISC,
    "PRICEMAT": PRICEMAT,
    "YIELDMAT": YIELDMAT,
    "RECEIVED": RECEIVED,
    "INTRATE": INTRATE,
    # Financial -- Treasury bills
    "TBILLEQ": TBILLEQ,
    "TBILLPRICE": TBILLPRICE,
    "TBILLYIELD": TBILLYIELD,
    # Financial -- misc
    "DOLLARDE": DOLLARDE,
    "DOLLARFR": DOLLARFR,
    "RRI": RRI,
    "PDURATION": PDURATION,
    "ISPMT": ISPMT,
    # Excel 365 -- lexical-scope higher-order functions (LET/LAMBDA in evaluator)
    "MAP": MAP,
    "REDUCE": REDUCE,
    "SCAN": SCAN,
    "BYROW": BYROW,
    "BYCOL": BYCOL,
    "MAKEARRAY": MAKEARRAY,
}
