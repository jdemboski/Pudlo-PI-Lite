import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))

from datetime import date
from _biz_days import biz_days

def test_five_days_ending_friday():
    fri = date(2026, 9, 11)  # a Friday
    result = biz_days(fri, 5)
    assert result == [
        date(2026, 9, 11),
        date(2026, 9, 10),
        date(2026, 9, 9),
        date(2026, 9, 8),
        date(2026, 9, 7),  # Monday — no weekend to skip in this particular window
    ]

def test_skips_weekend():
    mon = date(2026, 9, 14)  # Monday
    result = biz_days(mon, 3)
    assert result == [date(2026, 9, 14), date(2026, 9, 11), date(2026, 9, 10)]

def test_as_of_saturday_treated_as_prev_friday():
    sat = date(2026, 9, 12)
    result = biz_days(sat, 1)
    assert result == [date(2026, 9, 11)]

def test_n_zero_returns_empty():
    assert biz_days(date(2026, 9, 11), 0) == []
