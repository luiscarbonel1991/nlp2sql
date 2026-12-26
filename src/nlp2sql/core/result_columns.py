"""One key per column of a query result.

Pure Python, no I/O. Two columns of a result can have the same name: PostgreSQL calls every
COUNT without an alias ``count``. A row is a dict, which would keep one value of the two.
"""

from __future__ import annotations

from collections.abc import Sequence


def unique_column_names(names: Sequence[str]) -> list[str]:
    """``names`` with a number added to those that repeat an earlier one: ``count``, ``count_2``.

    The first column of each name keeps it. The next ones get the lowest number from 2 up
    that gives a name no column of the result has, also a later one: for ``n, n, n_2`` the
    second column is ``n_3``. Names are compared as dict keys are, so ``id`` and ``ID`` are
    two names. Names that do not repeat come back as they are.
    """
    own = set(names)
    if len(own) == len(names):
        return list(names)

    unique: list[str] = []
    # The last number tried for each name; 1 stands for the first column, which has none. Two
    # names never give the same numbered one, whose number is what follows its last underscore
    numbers: dict[str, int] = {}
    for name in names:
        key = name
        if name in numbers:
            while key in own:
                numbers[name] += 1
                key = f"{name}_{numbers[name]}"
        else:
            numbers[name] = 1
        unique.append(key)
    return unique
