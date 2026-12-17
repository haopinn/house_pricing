import math
from datetime import date

import pytest
from hypothesis import given, strategies as st

from scripts.pin_valuation_data import roc_date, unit_price_wan_ping

# Values as they arrive from Parquet or CSV text; int64 bounds the integers.
RAW = st.one_of(st.none(), st.floats(), st.integers(-2**63, 2**63 - 1), st.text(max_size=8))


@given(st.dates(date(1912, 1, 1), date(2910, 12, 31)))
def test_roc_date_reads_every_seven_digit_roc_day(day):
    assert roc_date(f"{day.year - 1911:03d}{day.month:02d}{day.day:02d}") == day


@given(st.text(max_size=10))
def test_roc_date_is_none_unless_seven_ascii_digits(text):
    assert roc_date(text) is None or (len(text) == 7 and text.isascii() and text.isdigit())


@given(st.floats(1e4, 1e10), st.floats(1, 1e4), st.floats(1e3, 1e8), st.floats(1, 1e3), st.floats(0.01, 100))
def test_unit_price_nets_out_parking_and_scales_with_the_total(total, area, parking, space, factor):
    base = unit_price_wan_ping(total, area, 0, 0)
    assert base > 0
    assert unit_price_wan_ping(total + parking, area + space, parking, space) == pytest.approx(base, rel=1e-6)
    assert unit_price_wan_ping(total * factor, area, 0, 0) == pytest.approx(base * factor, rel=1e-9)


@given(RAW, RAW, RAW, RAW)
def test_unit_price_is_none_or_a_finite_positive_price(total, area, parking, space):
    price = unit_price_wan_ping(total, area, parking, space)
    assert price is None or (math.isfinite(price) and price > 0)
