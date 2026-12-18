"""Hypothesis: the Silver DuckDB macros agree with the Python rules the deal book was built with, on any text.

The reference functions below are verbatim copies of the Python cleaning helpers (scripts/pin_valuation_data.py before
P2a), kept here as the oracle once the Python path is gone.
"""
import math
import re
from datetime import date
from pathlib import Path

import duckdb
import pytest
from hypothesis import example, find, given, settings, strategies as st

MACROS = Path(__file__).resolve().parents[1] / "dbt/macros/silver_functions.sql"


def macro_sql() -> str:
    text = MACROS.read_text(encoding="utf-8")
    return text.split("{% macro silver_functions() %}", 1)[1].split("{% endmacro %}", 1)[0]


@pytest.fixture(scope="module")
def con():
    connection = duckdb.connect()
    connection.execute(macro_sql())
    yield connection
    connection.close()


# ---- the Python oracle ----

def ref_text(value) -> str:
    return "" if value is None else str(value).strip()


def ref_number(text: str):
    cleaned = text.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def ref_roc_date(text: str):
    if not re.fullmatch(r"[0-9]{7}", text):
        return None
    try:
        return date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:7]))
    except ValueError:
        return None


def ref_int(text: str):
    return int(text) if re.fullmatch(r"[0-9]{1,3}", text) else None


def ref_age_years(completed, trade):
    if completed is None or completed > trade:
        return None
    return float(trade.year - completed.year - ((trade.month, trade.day) < (completed.month, completed.day)))


def ref_area(description: str) -> str:
    text = description.strip().replace("台", "臺")
    for suffix in ("不動產買賣", "土地預售屋買賣", "停車場預售屋買賣", "預售屋買賣", "不動產租賃"):
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def scalar(connection, sql, *args):
    return connection.execute(sql, list(args)).fetchone()[0]


# Every character str.strip() removes, plus near misses it keeps (zero-width space, BOM).
SPACES = "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2005\u200a\u2028\u2029\u202f\u205f\u3000\u200b\ufeff"
WORDS = st.text(alphabet=SPACES + "臺台北市區ab0", max_size=12)
# shortcut: only ASCII and full-width digits; float() also reads other scripts' digits, which no source uses
NUMBERS = st.text(alphabet="0123456789０１２３４５６７８９.eE+-_, \u3000\tnaif", max_size=14)
DATES = st.dates(min_value=date(1900, 1, 1), max_value=date(2100, 12, 31))


@settings(max_examples=400, deadline=None)
@given(value=st.one_of(st.none(), WORDS))
@example("\u3000 信義區 \u3000")
@example("\u200b信義區")
@example("\x1c")
def test_text_is_python_strip(con, value):
    assert scalar(con, "select py_text(?)", value) == ref_text(value)


@settings(max_examples=600, deadline=None)
@given(raw=NUMBERS)
@example("12_000_000")
@example("１００")
@example("1__0")
@example("1e400")
@example(" 1,000 ")
@example("inf")
def test_number_is_python_float(con, raw):
    text = ref_text(raw)
    assert scalar(con, "select py_number(py_text(?))", raw) == ref_number(text)


@settings(max_examples=400, deadline=None)
@given(raw=st.one_of(st.text(alphabet="0123456789", min_size=5, max_size=9), st.text(alphabet="0123456789１ ", max_size=8)))
@example("1130229")
@example("1120229")
@example("0000101")
@example("1131301")
def test_roc_date_is_python(con, raw):
    text = ref_text(raw)
    assert scalar(con, "select py_roc_date(py_text(?))", raw) == ref_roc_date(text)


@settings(max_examples=300, deadline=None)
@given(raw=st.text(alphabet="0123456789１ -", max_size=5))
def test_int_is_python(con, raw):
    text = ref_text(raw)
    assert scalar(con, "select py_int(py_text(?))", raw) == ref_int(text)


@settings(max_examples=300, deadline=None)
@given(completed=st.one_of(st.none(), DATES), trade=DATES)
@example(date(2000, 2, 29), date(2001, 2, 28))
@example(date(2011, 3, 16), date(2024, 3, 15))
def test_age_is_python(con, completed, trade):
    assert scalar(con, "select py_age_years(CAST(? AS DATE), CAST(? AS DATE))", completed, trade) == ref_age_years(completed, trade)


@settings(max_examples=300, deadline=None)
@given(head=WORDS, suffix=st.sampled_from(["", "不動產買賣", "土地預售屋買賣", "停車場預售屋買賣", "預售屋買賣", "不動產租賃",
                                          "預售屋買賣不動產買賣"]), tail=st.sampled_from(["", " ", "\u3000"]))
def test_area_name_is_python(con, head, suffix, tail):
    description = head + suffix + tail
    assert scalar(con, "select lvr_area(?)", description) == ref_area(description)


def test_the_properties_catch_an_ascii_only_strip():
    """Mutation check: with DuckDB's trim() in place of py_strip the text property finds a counterexample."""
    broken = duckdb.connect()
    broken.execute(macro_sql().replace(
        "CREATE OR REPLACE MACRO py_text(s) AS coalesce(py_strip(s), '');",
        "CREATE OR REPLACE MACRO py_text(s) AS coalesce(trim(s), '');"))
    found = find(WORDS, lambda value: scalar(broken, "select py_text(?)", value) != ref_text(value))
    assert found.strip() != found.strip(" ")


def test_the_properties_catch_a_plain_cast():
    """Mutation check: a plain TRY_CAST in place of the float() grammar disagrees with Python somewhere."""
    broken = duckdb.connect()
    sql = macro_sql()
    start = sql.index("CREATE OR REPLACE MACRO py_number(t)")
    end = sql.index("CREATE OR REPLACE MACRO py_roc_date")
    broken.execute(sql[:start] + "CREATE OR REPLACE MACRO py_number(t) AS TRY_CAST(replace(t, ',', '') AS DOUBLE);\n"
                   + sql[end:])
    find(NUMBERS, lambda raw: scalar(broken, "select py_number(py_text(?))", raw) != ref_number(ref_text(raw)))
