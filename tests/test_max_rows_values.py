"""The values a row cap takes: a whole number from 1 up, or None for every row (#160)."""

import numbers

import pytest

from nlp2sql.core.row_limit import (
    DEFAULT_MAX_ROWS,
    MAX_ROWS_CEILING,
    NOT_GIVEN,
    check_max_rows,
    cut_rows,
    parse_max_rows,
)


class WholeNumber:
    """A whole number that is not an int, as numpy.int64 is, without needing numpy."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __int__(self) -> int:
        return self.value


numbers.Integral.register(WholeNumber)


def test_the_default_is_1000_rows() -> None:
    assert DEFAULT_MAX_ROWS == 1000  # noqa: PLR2004
    assert repr(NOT_GIVEN) == "NOT_GIVEN"


@pytest.mark.parametrize("value", [1, 1000, MAX_ROWS_CEILING, None], ids=["one", "thousand", "ceiling", "none"])
def test_whole_numbers_from_1_and_none_are_caps(value: int | None) -> None:
    assert check_max_rows(value) == value


def test_a_whole_number_that_is_not_an_int_is_returned_as_an_int() -> None:
    checked = check_max_rows(WholeNumber(250))

    assert checked == 250  # noqa: PLR2004
    assert type(checked) is int


@pytest.mark.parametrize("value", [True, False, 1.5, 100.0, "all", "100"], ids=repr)
def test_other_types_are_a_type_error(value: object) -> None:
    with pytest.raises(TypeError, match=r"^max_rows must be a whole number of 1 or more, or None for every row; got "):
        check_max_rows(value)


@pytest.mark.parametrize("value", [0, -1, MAX_ROWS_CEILING + 1], ids=["zero", "negative", "above-the-ceiling"])
def test_numbers_out_of_range_are_a_value_error(value: int) -> None:
    with pytest.raises(ValueError, match=rf"^limit must be .*, or None for every row; got {value}$"):
        check_max_rows(value, name="limit")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("all", None), ("ALL ", None), (" All", None), ("500", 500), ("0001000", 1000), (" 7 ", 7)],
)
def test_parse_reads_all_and_digits(text: str, expected: int | None) -> None:
    assert parse_max_rows(text) == expected


@pytest.mark.parametrize(
    "text",
    ["0", "-5", "1.5", "1e3", "1,000", "1_000", "+5", "abc", "none", "unlimited", "", str(MAX_ROWS_CEILING + 1)],
)
def test_parse_refuses_anything_else_and_names_the_source(text: str) -> None:
    expected = r"^NLP2SQL_MAX_ROWS must be a whole number of 1 or more, or all; got "
    with pytest.raises(ValueError, match=expected) as error:
        parse_max_rows(text)

    assert repr(text) in str(error.value)


def test_parse_names_another_source() -> None:
    with pytest.raises(ValueError, match=r"^--max-rows must be"):
        parse_max_rows("0", source="--max-rows")


def test_cut_keeps_the_first_rows_and_says_whether_there_were_more() -> None:
    rows = [1, 2, 3, 4]

    assert cut_rows(rows, 3) == ([1, 2, 3], True)
    assert cut_rows(rows, 4) == ([1, 2, 3, 4], False)
    assert cut_rows(rows, 10) == ([1, 2, 3, 4], False)
    assert cut_rows(rows, None) == ([1, 2, 3, 4], False)
    assert cut_rows([], 1) == ([], False)
