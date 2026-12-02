"""Compare the result sets two engines returned for the same query.

Athena returns every value as a string, so comparison works on strings:
- numbers are compared at the precision of the less precise value
  (v3 returns avg(decimal) as a decimal, DuckDB may return a longer double);
- dates/timestamps are normalised ("1995-03-15 00:00:00.000" == "1995-03-15");
- rows are compared as sorted lists, so row order does not matter.
"""

import math
import re
from dataclasses import dataclass

_NUMBER = re.compile(r"^-?\d+(\.\d+)?([eE][-+]?\d+)?$")
_MIDNIGHT = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T]00:00:00(\.0+)?$")


@dataclass
class Comparison:
    query_id: str
    status: str  # MATCH, MISMATCH, or SKIPPED (one side failed)
    rows_a: int | None
    rows_b: int | None
    detail: str = ""


def _decimals(text: str) -> int:
    if "e" in text.lower():
        return 15
    return len(text.split(".", 1)[1]) if "." in text else 0


def values_equal(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return a is b
    if a == b:
        return True
    if _NUMBER.match(a) and _NUMBER.match(b):
        fa, fb = float(a), float(b)
        # Half a unit in the last shown place: 25.52 == 25.5220058, but 91123 != 91124.
        tolerance = 0.5 * 10 ** -min(_decimals(a), _decimals(b))
        return abs(fa - fb) <= tolerance * (1 + 1e-9) or math.isclose(fa, fb, rel_tol=1e-9)
    return _normalise_text(a) == _normalise_text(b)


def _normalise_text(value: str) -> str:
    match = _MIDNIGHT.match(value)
    return match.group(1) if match else value.rstrip()


def _sort_key(row: list[str | None]) -> tuple:
    """Sort numbers numerically (rounded) and text as text, so both sides line up."""
    key = []
    for v in row:
        if v is None:
            key.append((0, 0.0, ""))
        elif _NUMBER.match(v):
            key.append((1, round(float(v), 2), ""))
        else:
            key.append((2, 0.0, _normalise_text(v)))
    return tuple(key)


def compare(query_id: str, rows_a: list[list[str | None]] | None, rows_b: list[list[str | None]] | None) -> Comparison:
    if rows_a is None or rows_b is None:
        return Comparison(query_id, "SKIPPED", _len(rows_a), _len(rows_b), "query failed on at least one engine")

    if len(rows_a) != len(rows_b):
        return Comparison(query_id, "MISMATCH", len(rows_a), len(rows_b), "row count differs")

    width_a = len(rows_a[0]) if rows_a else 0
    width_b = len(rows_b[0]) if rows_b else 0
    if width_a != width_b:
        return Comparison(query_id, "MISMATCH", len(rows_a), len(rows_b), f"column count {width_a} vs {width_b}")

    sorted_a = sorted(rows_a, key=_sort_key)
    sorted_b = sorted(rows_b, key=_sort_key)
    for i, (ra, rb) in enumerate(zip(sorted_a, sorted_b)):
        for j, (va, vb) in enumerate(zip(ra, rb)):
            if not values_equal(va, vb):
                return Comparison(
                    query_id, "MISMATCH", len(rows_a), len(rows_b),
                    f"sorted row {i}, column {j}: {va!r} vs {vb!r}",
                )
    return Comparison(query_id, "MATCH", len(rows_a), len(rows_b))


def _len(rows) -> int | None:
    return None if rows is None else len(rows)
