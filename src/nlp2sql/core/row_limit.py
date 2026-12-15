"""The row cap of an executed query: its default, the values it takes and the cut.

Pure Python, no I/O. A cap is a whole number of rows from 1 to MAX_ROWS_CEILING, or None
for no cap: then the SQL runs as written and every row comes back.
"""

from __future__ import annotations

import numbers
from enum import Enum
from typing import TypeVar

# Most rows a query returns when the caller sets no cap
DEFAULT_MAX_ROWS = 1000
# The repositories send LIMIT cap + 1, which must fit a signed 64-bit integer: the
# largest LIMIT PostgreSQL takes
MAX_ROWS_CEILING = 2**63 - 2

_Row = TypeVar("_Row")


class _NotGiven(Enum):
    """An argument the caller left out, where None already means no cap."""

    NOT_GIVEN = "NOT_GIVEN"

    def __repr__(self) -> str:
        return "NOT_GIVEN"


NOT_GIVEN = _NotGiven.NOT_GIVEN


def check_max_rows(value: object, *, name: str = "max_rows") -> int | None:
    """``value`` if it is None or a whole number from 1 to MAX_ROWS_CEILING, as an int.

    A whole number is any ``numbers.Integral`` but ``bool``, so a ``numpy.int64`` works.
    0 never means no cap: None does.

    Args:
        value: The cap to check.
        name: The name of the argument, for the error.

    Raises:
        TypeError: For ``bool``, ``float``, ``str`` (``"all"`` included) and anything else that
            is not a whole number or None.
        ValueError: For a whole number below 1 or above MAX_ROWS_CEILING.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise TypeError(
            f"{name} must be a whole number of 1 or more, or None for every row; got {value!r} ({type(value).__name__})"
        )
    number = int(value)
    if number < 1:
        raise ValueError(f"{name} must be 1 or more, or None for every row; got {number}")
    if number > MAX_ROWS_CEILING:
        raise ValueError(f"{name} must be at most {MAX_ROWS_CEILING}, or None for every row; got {number}")
    return number


def parse_max_rows(text: str, *, source: str = "NLP2SQL_MAX_ROWS") -> int | None:
    """The cap that ``text`` names: ``all`` is None, digits are that number of rows.

    ``all`` is read in any case, and spaces around the text are ignored. The digits are
    ASCII digits only, so ``1,000``, ``1_000``, ``1e3`` and ``+5`` are refused.

    Args:
        text: The text to read, such as the value of an environment variable.
        source: Where the text comes from, for the error.

    Raises:
        ValueError: For anything else, and for a number below 1 or above MAX_ROWS_CEILING:
            ``NLP2SQL_MAX_ROWS must be a whole number of 1 or more, or all; got '0'``.
    """
    stripped = text.strip()
    if stripped.lower() == "all":
        return None
    if stripped.isascii() and stripped.isdigit():
        try:
            return check_max_rows(int(stripped), name=source)
        except ValueError:
            pass
    raise ValueError(f"{source} must be a whole number of 1 or more, or all; got {text!r}")


def cut_rows(rows: list[_Row], cap: int | None) -> tuple[list[_Row], bool]:
    """The first ``cap`` rows, and whether there were more; every row when ``cap`` is None."""
    if cap is None:
        return rows, False
    return rows[:cap], len(rows) > cap
