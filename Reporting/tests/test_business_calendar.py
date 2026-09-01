"""tests/test_business_calendar.py — tests for shared/scripts/business_calendar.py

Coverage targets
----------------
TestParseIsoDate            — parse_iso_date (10 tests)
TestFromConfig               — BusinessCalendar.from_config (8 tests)
TestIsBusinessDay             — is_business_day (7 tests)
TestAddBusinessDays           — add_business_days / next_business_day / previous_business_day (9 tests)
TestBusinessDaysBetween       — business_days_between / age_in_business_days (10 tests)
                                                    Total ~44
"""
from __future__ import annotations

from datetime import date

import business_calendar
from business_calendar import BusinessCalendar, parse_iso_date


# ===========================================================================
# TestParseIsoDate
# ===========================================================================

class TestParseIsoDate:

    def test_date_only(self):
        assert parse_iso_date("2026-08-31") == date(2026, 8, 31)

    def test_datetime_with_z_suffix(self):
        assert parse_iso_date("2026-08-31T10:15:00Z") == date(2026, 8, 31)

    def test_datetime_without_suffix(self):
        assert parse_iso_date("2026-08-31T10:15:00") == date(2026, 8, 31)

    def test_datetime_with_fractional_seconds(self):
        assert parse_iso_date("2026-08-31T10:15:00.123456") == date(2026, 8, 31)

    def test_datetime_with_fractional_seconds_and_z(self):
        assert parse_iso_date("2026-08-31T10:15:00.123456Z") == date(2026, 8, 31)

    def test_datetime_with_space_separator(self):
        assert parse_iso_date("2026-08-31 10:15:00") == date(2026, 8, 31)

    def test_datetime_with_offset(self):
        assert parse_iso_date("2026-08-31T10:15:00+05:00") == date(2026, 8, 31)

    def test_none_returns_none(self):
        assert parse_iso_date(None) is None

    def test_empty_string_returns_none(self):
        assert parse_iso_date("") is None

    def test_whitespace_only_returns_none(self):
        assert parse_iso_date("   ") is None

    def test_garbage_string_returns_none(self):
        assert parse_iso_date("not-a-date") is None

    def test_partial_garbage_returns_none(self):
        assert parse_iso_date("2026-13-99") is None

    def test_non_string_value_coerced(self):
        # Defensive: an int slipping through is stringified, not raised on.
        # "20260831" happens to be a valid basic-format ISO date, so it parses.
        assert parse_iso_date(20260831) == date(2026, 8, 31)

    def test_non_string_unparseable_value_coerced_to_none(self):
        assert parse_iso_date(12345) is None


# ===========================================================================
# TestFromConfig
# ===========================================================================

class TestFromConfig:

    def test_none_config_defaults_to_sat_sun_weekend(self):
        cal = BusinessCalendar.from_config(None)
        assert cal.weekend_days == frozenset({5, 6})
        assert cal.holidays == frozenset()

    def test_empty_config_defaults_to_sat_sun_weekend(self):
        cal = BusinessCalendar.from_config({})
        assert cal.weekend_days == frozenset({5, 6})

    def test_missing_business_calendar_key_uses_defaults(self):
        cal = BusinessCalendar.from_config({"client": "SW"})
        assert cal.weekend_days == frozenset({5, 6})
        assert cal.holidays == frozenset()

    def test_custom_weekend_days(self):
        # Friday/Saturday weekend (common in some regions).
        cal = BusinessCalendar.from_config({"business_calendar": {"weekend_days": [4, 5]}})
        assert cal.weekend_days == frozenset({4, 5})

    def test_holidays_parsed_from_iso_strings(self):
        cal = BusinessCalendar.from_config(
            {"business_calendar": {"holidays": ["2026-01-01", "2026-12-25"]}}
        )
        assert date(2026, 1, 1) in cal.holidays
        assert date(2026, 12, 25) in cal.holidays
        assert len(cal.holidays) == 2

    def test_unparseable_holiday_string_is_skipped_not_raised(self):
        cal = BusinessCalendar.from_config(
            {"business_calendar": {"holidays": ["2026-01-01", "not-a-date"]}}
        )
        assert cal.holidays == frozenset({date(2026, 1, 1)})

    def test_empty_holidays_list(self):
        cal = BusinessCalendar.from_config({"business_calendar": {"holidays": []}})
        assert cal.holidays == frozenset()

    def test_weekend_days_empty_list_falls_back_to_default(self):
        # An empty list is falsy, so from_config treats it like "not configured".
        cal = BusinessCalendar.from_config({"business_calendar": {"weekend_days": []}})
        assert cal.weekend_days == frozenset({5, 6})

    def test_full_config_shape(self):
        cal = BusinessCalendar.from_config({
            "client": "SW",
            "business_calendar": {
                "weekend_days": [5, 6],
                "holidays": ["2026-07-04"],
            },
        })
        assert cal.weekend_days == frozenset({5, 6})
        assert cal.holidays == frozenset({date(2026, 7, 4)})


# ===========================================================================
# TestIsBusinessDay
# ===========================================================================

class TestIsBusinessDay:

    def test_weekday_is_business_day(self):
        cal = BusinessCalendar()
        assert cal.is_business_day(date(2026, 8, 31)) is True  # Monday

    def test_saturday_is_not_business_day(self):
        cal = BusinessCalendar()
        assert cal.is_business_day(date(2026, 8, 29)) is False

    def test_sunday_is_not_business_day(self):
        cal = BusinessCalendar()
        assert cal.is_business_day(date(2026, 8, 30)) is False

    def test_holiday_on_weekday_is_not_business_day(self):
        cal = BusinessCalendar(holidays=frozenset({date(2026, 12, 25)}))
        assert cal.is_business_day(date(2026, 12, 25)) is False

    def test_non_holiday_weekday_is_business_day(self):
        cal = BusinessCalendar(holidays=frozenset({date(2026, 12, 25)}))
        assert cal.is_business_day(date(2026, 12, 24)) is True

    def test_custom_weekend_friday_saturday(self):
        cal = BusinessCalendar(weekend_days=frozenset({4, 5}))
        assert cal.is_business_day(date(2026, 9, 4)) is False   # Friday
        assert cal.is_business_day(date(2026, 9, 6)) is True    # Sunday is a workday here

    def test_holiday_falling_on_weekend_is_still_not_business_day(self):
        # 2026-08-29 is a Saturday; listing it as a holiday too must not crash
        # or double-count — it's already excluded by the weekend check.
        cal = BusinessCalendar(holidays=frozenset({date(2026, 8, 29)}))
        assert cal.is_business_day(date(2026, 8, 29)) is False


# ===========================================================================
# TestAddBusinessDays
# ===========================================================================

class TestAddBusinessDays:

    def test_add_zero_returns_same_date(self):
        cal = BusinessCalendar()
        d = date(2026, 8, 31)
        assert cal.add_business_days(d, 0) == d

    def test_add_one_business_day_midweek(self):
        cal = BusinessCalendar()
        assert cal.add_business_days(date(2026, 8, 31), 1) == date(2026, 9, 1)  # Mon -> Tue

    def test_add_one_business_day_skips_weekend(self):
        cal = BusinessCalendar()
        assert cal.add_business_days(date(2026, 8, 28), 1) == date(2026, 8, 31)  # Fri -> Mon

    def test_add_five_business_days_spans_one_weekend(self):
        cal = BusinessCalendar()
        # Mon 8/24 + 5 business days -> Mon 8/31 (skips the 8/29-8/30 weekend)
        assert cal.add_business_days(date(2026, 8, 24), 5) == date(2026, 8, 31)

    def test_add_business_days_skips_holiday(self):
        cal = BusinessCalendar(holidays=frozenset({date(2026, 9, 1)}))
        # Mon 8/31 + 1 business day would normally be Tue 9/1, but that's a holiday -> Wed 9/2
        assert cal.add_business_days(date(2026, 8, 31), 1) == date(2026, 9, 2)

    def test_subtract_business_days_negative_amount(self):
        cal = BusinessCalendar()
        assert cal.add_business_days(date(2026, 8, 31), -1) == date(2026, 8, 28)  # Mon -> prior Fri

    def test_next_business_day_from_friday(self):
        cal = BusinessCalendar()
        assert cal.next_business_day(date(2026, 8, 28)) == date(2026, 8, 31)

    def test_previous_business_day_from_monday(self):
        cal = BusinessCalendar()
        assert cal.previous_business_day(date(2026, 8, 31)) == date(2026, 8, 28)

    def test_add_business_days_custom_weekend(self):
        cal = BusinessCalendar(weekend_days=frozenset({4, 5}))  # Fri/Sat weekend
        # Thu 9/3 + 1 business day skips Fri/Sat -> Sun 9/6
        assert cal.add_business_days(date(2026, 9, 3), 1) == date(2026, 9, 6)


# ===========================================================================
# TestBusinessDaysBetween
# ===========================================================================

class TestBusinessDaysBetween:

    def test_same_day_is_zero(self):
        cal = BusinessCalendar()
        d = date(2026, 8, 31)
        assert cal.business_days_between(d, d) == 0

    def test_consecutive_weekdays_is_one(self):
        cal = BusinessCalendar()
        assert cal.business_days_between(date(2026, 8, 31), date(2026, 9, 1)) == 1

    def test_full_business_week_is_five(self):
        cal = BusinessCalendar()
        # Mon 8/24 to Mon 8/31 = 5 business days (Tue,Wed,Thu,Fri,Mon)
        assert cal.business_days_between(date(2026, 8, 24), date(2026, 8, 31)) == 5

    def test_spans_weekend_excludes_weekend_days(self):
        cal = BusinessCalendar()
        # Fri 8/28 to Mon 8/31 = 1 business day (just Monday; Sat/Sun excluded)
        assert cal.business_days_between(date(2026, 8, 28), date(2026, 8, 31)) == 1

    def test_spans_holiday_excludes_holiday(self):
        cal = BusinessCalendar(holidays=frozenset({date(2026, 9, 1)}))
        # Mon 8/31 to Wed 9/2 would normally be 2 (Tue, Wed) but Tue 9/1 is a holiday -> 1
        assert cal.business_days_between(date(2026, 8, 31), date(2026, 9, 2)) == 1

    def test_reversed_dates_returns_negative(self):
        cal = BusinessCalendar()
        assert cal.business_days_between(date(2026, 8, 31), date(2026, 8, 28)) == -1

    def test_negative_result_is_symmetric_with_positive(self):
        cal = BusinessCalendar()
        forward = cal.business_days_between(date(2026, 8, 24), date(2026, 8, 31))
        backward = cal.business_days_between(date(2026, 8, 31), date(2026, 8, 24))
        assert backward == -forward

    def test_purely_weekend_range_is_zero(self):
        cal = BusinessCalendar()
        # Sat 8/29 to Sun 8/30 — no business days elapse.
        assert cal.business_days_between(date(2026, 8, 29), date(2026, 8, 30)) == 0

    def test_age_in_business_days_matches_business_days_between(self):
        cal = BusinessCalendar()
        ref = date(2026, 8, 24)
        as_of = date(2026, 8, 31)
        assert cal.age_in_business_days(ref, as_of) == cal.business_days_between(ref, as_of)

    def test_custom_weekend_changes_the_count(self):
        default_cal = BusinessCalendar()
        friday_saturday_cal = BusinessCalendar(weekend_days=frozenset({4, 5}))
        # Thu 9/3 to Fri 9/4 (a single day step): Friday is a business day under
        # the default Sat/Sun weekend, but a weekend day under a Fri/Sat weekend.
        default_count = default_cal.business_days_between(date(2026, 9, 3), date(2026, 9, 4))
        custom_count = friday_saturday_cal.business_days_between(date(2026, 9, 3), date(2026, 9, 4))
        assert default_count == 1
        assert custom_count == 0


# ===========================================================================
# Module-level sanity
# ===========================================================================

class TestModuleDefaults:

    def test_default_calendar_has_sat_sun_weekend(self):
        cal = BusinessCalendar()
        assert cal.weekend_days == frozenset({5, 6})
        assert cal.holidays == frozenset()

    def test_default_weekend_constant_matches_dataclass_default(self):
        assert business_calendar._DEFAULT_WEEKEND_DAYS == frozenset({5, 6})
